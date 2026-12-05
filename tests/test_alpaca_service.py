"""Tests for the Alpaca client and the ``market_data`` tool's lookups."""

import json
import unittest
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List

import httpx

from src.services import alpaca_service as alpaca
from src.services.alpaca_service import AlpacaClient, AlpacaError

TODAY = date(2026, 11, 12)

AAPL = {
    "latestTrade": {"p": 200.0, "s": 100, "t": "2026-11-12T20:59:59.123456789Z"},
    "latestQuote": {"bp": 199.9, "ap": 200.1, "t": "2026-11-12T20:59:59Z"},
    "dailyBar": {"o": 198.0, "h": 201.5, "l": 197.5, "c": 200.0, "v": 1_500_000},
    "prevDailyBar": {"c": 196.0},
}


def _option(bid: float, ask: float) -> Dict[str, Any]:
    return {"latestQuote": {"bp": bid, "ap": ask}, "latestTrade": {"p": bid}, "impliedVolatility": 0.31,
            "greeks": {"delta": 0.52}}


class _Api:
    """A stand-in for Alpaca: answers by path and records every request."""

    def __init__(self, routes: Dict[str, Any]):
        self.routes = routes
        self.requests: List[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.routes.get(request.url.path)
        if answer is None:
            return httpx.Response(404, json={"message": "not found"})
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)


def _client(routes: Dict[str, Any], clock: List[float]) -> tuple[AlpacaClient, _Api]:
    api = _Api(routes)
    return AlpacaClient("key", "secret", transport=httpx.MockTransport(api), monotonic=lambda: clock[0]), api


class TestSymbols(unittest.TestCase):
    def test_option_symbols_are_read(self):
        contract = alpaca.parse_option("AAPL261120C00230000")
        assert contract is not None
        self.assertEqual((contract.underlying, contract.expiration, contract.kind, contract.strike),
                         ("AAPL", date(2026, 11, 20), "call", Decimal("230")))
        self.assertEqual(contract.describe(), "AAPL $230 call exp 2026-11-20")
        self.assertEqual(alpaca.parse_option("SPY261120P00612500").strike, Decimal("612.5"))  # type: ignore[union-attr]

    def test_stocks_and_junk_are_not_options(self):
        self.assertIsNone(alpaca.parse_option("AAPL"))
        self.assertIsNone(alpaca.parse_option("AAPL269999C00230000"))
        self.assertTrue(alpaca.is_stock_symbol("BRK.B"))
        self.assertFalse(alpaca.is_stock_symbol("AAPL261120C00230000"))
        self.assertEqual(alpaca.clean_symbol(" $aapl "), "AAPL")


class TestClient(unittest.IsolatedAsyncioTestCase):
    async def test_quotes_are_cached_for_a_minute(self):
        clock = [0.0]
        client, api = _client({"/v2/stocks/snapshots": {"AAPL": AAPL}}, clock)
        await client.stock_snapshots(["AAPL"])
        clock[0] = 59.0
        await client.stock_snapshots(["AAPL"])
        self.assertEqual(len(api.requests), 1)
        clock[0] = 61.0
        await client.stock_snapshots(["AAPL"])
        self.assertEqual(len(api.requests), 2)
        self.assertEqual(api.requests[0].headers["APCA-API-KEY-ID"], "key")

    async def test_orders_only_go_to_the_paper_account(self):
        client, api = _client({"/v2/orders": {"id": "abc", "status": "accepted"}}, [0.0])
        await client.submit_order({"symbol": "AAPL", "qty": "1", "side": "buy"})
        self.assertEqual(api.requests[0].url.host, "paper-api.alpaca.markets")
        self.assertEqual(json.loads(api.requests[0].content)["symbol"], "AAPL")

    async def test_a_refusal_carries_alpacas_reason(self):
        client, _ = _client(
            {"/v2/orders": httpx.Response(403, json={"message": "insufficient buying power"})}, [0.0])
        with self.assertRaises(AlpacaError) as caught:
            await client.submit_order({"symbol": "AAPL"})
        self.assertIn("insufficient buying power", str(caught.exception))

    async def test_prices_cover_stocks_and_options(self):
        client, _ = _client({
            "/v2/stocks/snapshots": {"AAPL": AAPL},
            "/v1beta1/options/snapshots": {"snapshots": {"AAPL261120C00200000": _option(3.0, 3.2)}},
        }, [0.0])
        prices = await client.prices(["AAPL", "AAPL261120C00200000", "NOPE"])
        self.assertEqual(prices, {"AAPL": Decimal("200.0"), "AAPL261120C00200000": Decimal("3.1")})


class TestMarketDataText(unittest.IsolatedAsyncioTestCase):
    async def test_quote_lines(self):
        client, _ = _client({
            "/v2/stocks/snapshots": {"AAPL": AAPL},
            "/v1beta1/options/snapshots": {"snapshots": {"AAPL261120C00200000": _option(3.0, 3.2)}},
        }, [0.0])
        text = await alpaca.quote_text(client, ["aapl", "AAPL261120C00200000", "ZZZZ"])
        self.assertIn("AAPL: $200.00 (+2.04% vs prev close $196.00)", text)
        self.assertIn("bid $199.90 ask $200.10", text)
        self.assertIn("as of 2026-11-12 15:59 ET", text)
        self.assertIn("AAPL261120C00200000 (AAPL $200 call exp 2026-11-20): bid $3.00 ask $3.20", text)
        self.assertIn("IV 31% · delta 0.52", text)
        self.assertIn("ZZZZ: no quote", text)

    async def test_history(self):
        bars = [{"t": "2026-10-12T04:00:00Z", "c": 180.0, "h": 182.0, "l": 179.0},
                {"t": "2026-11-11T05:00:00Z", "c": 198.0, "h": 203.0, "l": 195.0}]
        client, api = _client({"/v2/stocks/bars": {"bars": {"AAPL": bars}}}, [0.0])
        text = await alpaca.history_text(client, "AAPL", "1mo", TODAY)
        self.assertIn("AAPL 1mo (1Day bars, split-adjusted): $180.00 → $198.00 (+10.00%), high $203.00, low $179.00",
                      text)
        self.assertIn("2026-10-12 180.00, 2026-11-11 198.00", text)
        self.assertEqual(api.requests[0].url.params["start"], "2026-10-12")
        self.assertEqual(await alpaca.history_text(_client({}, [0.0])[0], "ZZZZ", "1mo", TODAY), "")

    async def test_chain_shows_the_nearest_expiration(self):
        client, api = _client({
            "/v2/stocks/snapshots": {"AAPL": AAPL},
            "/v1beta1/options/snapshots/AAPL": {"snapshots": {
                "AAPL261120C00200000": _option(3.0, 3.2),
                "AAPL261120P00195000": _option(1.0, 1.1),
                "AAPL261127C00200000": _option(4.0, 4.2),
            }},
        }, [0.0])
        text = await alpaca.chain_text(client, "AAPL", "both", "", 0, 0, TODAY)
        lines = text.splitlines()
        self.assertEqual(lines[0], "AAPL at $200.00; options expiring 2026-11-20, strikes $184–$216:")
        self.assertTrue(lines[1].startswith("AAPL261120P00195000"))
        self.assertTrue(lines[2].startswith("AAPL261120C00200000"))
        self.assertIn("Other expirations in the next few weeks: 2026-11-27", text)
        params = api.requests[-1].url.params
        self.assertEqual((params["expiration_date_gte"], params["expiration_date_lte"]), ("2026-11-12", "2026-12-17"))
        self.assertNotIn("type", params)

    async def test_chain_of_an_unknown_stock(self):
        client, _ = _client({"/v2/stocks/snapshots": {}}, [0.0])
        with self.assertRaises(AlpacaError):
            await alpaca.chain_text(client, "ZZZZ", "call", "", 0, 0, TODAY)


BTC = {
    "latestTrade": {"p": 50000.5, "t": "2026-11-12T20:59:59Z"},
    "latestQuote": {"bp": 50000.0, "ap": 50001.0, "t": "2026-11-12T20:59:59Z"},
    "dailyBar": {"h": 51000.0, "l": 49000.0, "c": 50000.5},
    "prevDailyBar": {"c": 48000.0},
}


class TestCryptoAndExtras(unittest.IsolatedAsyncioTestCase):
    def test_coin_symbols(self):
        self.assertEqual(alpaca.clean_symbol("btc-usd"), "BTC/USD")
        self.assertTrue(alpaca.is_crypto_symbol("BTC/USD"))
        self.assertFalse(alpaca.is_crypto_symbol("BTC"))  # a stock ticker (an ETF), not the coin
        self.assertFalse(alpaca.is_stock_symbol("BTC/USD"))
        self.assertEqual(alpaca.same_symbol("BTC/USD"), "BTCUSD")

    async def test_coin_quotes_and_prices(self):
        client, api = _client({"/v1beta3/crypto/us/snapshots": {"snapshots": {"BTC/USD": BTC}}}, [0.0])
        self.assertEqual(await client.prices(["BTC/USD"]), {"BTC/USD": Decimal("50000.5")})
        text = await alpaca.quote_text(client, ["BTC/USD"])
        self.assertIn("BTC/USD: $50,000.50 (+4.17% vs prev close $48,000.00) · bid $50,000.00 ask $50,001.00", text)
        self.assertIn("day (UTC) $49,000.00–$51,000.00", text)
        self.assertEqual(api.requests[0].url.params["symbols"], "BTC/USD")

    async def test_coin_history(self):
        bars = [{"t": "2026-10-12T00:00:00Z", "c": 0.00001, "h": 0.00002, "l": 0.000009},
                {"t": "2026-11-11T00:00:00Z", "c": 0.00002, "h": 0.00002, "l": 0.00001}]
        client, api = _client({"/v1beta3/crypto/us/bars": {"bars": {"SHIB/USD": bars}}}, [0.0])
        text = await alpaca.history_text(client, "SHIB/USD", "1mo", TODAY)
        self.assertIn("SHIB/USD 1mo (1Day bars): $0.00001 → $0.00002 (+100.00%)", text)
        self.assertEqual(api.requests[0].url.params["start"], "2026-10-13")  # exactly 30 days

    async def test_coin_bars_follow_pages(self):
        pages = iter([{"bars": {"BTC/USD": [{"t": "2026-11-11T00:00:00Z", "c": 1.0}]}, "next_page_token": "x"},
                      {"bars": {"BTC/USD": [{"t": "2026-11-12T00:00:00Z", "c": 2.0}]}, "next_page_token": None}])
        api = _Api({})
        transport = httpx.MockTransport(lambda r: (api.requests.append(r), httpx.Response(200, json=next(pages)))[1])
        client = AlpacaClient("key", "secret", transport=transport, monotonic=lambda: 0.0)
        self.assertEqual(len(await client.crypto_bars("BTC/USD", "1Day", TODAY)), 2)
        self.assertEqual(api.requests[1].url.params["page_token"], "x")

    async def test_news(self):
        client, api = _client({"/v1beta1/news": {"news": [{
            "headline": "Apple does a thing", "summary": "It did.", "created_at": "2026-11-12T15:00:00Z",
            "source": "benzinga", "symbols": ["AAPL"], "url": "https://example.com/a"}]}}, [0.0])
        text = await alpaca.news_text(client, ["aapl"])
        self.assertEqual(text, "Latest news about AAPL, newest first:\n- 2026-11-12 10:00 ET · benzinga · Apple does a "
                               "thing [AAPL]: It did. <https://example.com/a>")
        self.assertEqual(api.requests[0].url.params["symbols"], "AAPL")
        self.assertTrue((await alpaca.news_text(client, [])).startswith("Latest market news"))
        self.assertIn("doesn't cover coins", await alpaca.news_text(client, ["BTC/USD"]))

    async def test_movers_and_most_active(self):
        client, api = _client({
            "/v1beta1/screener/crypto/movers": {
                "gainers": [{"symbol": "UNI/BTC", "price": 0.0001, "percent_change": 9.0, "change": 0.00001},
                            {"symbol": "SKY/USD", "price": 0.042206, "percent_change": 5.37, "change": 0.002}],
                "losers": [{"symbol": "ETH/USD", "price": 1400.5, "percent_change": -4.2, "change": -60}],
                "last_updated": "2026-11-12T15:00:00Z"},
            "/v1beta1/screener/stocks/most-actives": {
                "most_actives": [{"symbol": "NVDA", "volume": 346545528, "trade_count": 4351027}],
                "last_updated": "2026-11-12T15:00:00Z"},
        }, [0.0])
        text = await alpaca.movers_text(client, "crypto")
        self.assertIn("Gainers: SKY/USD $0.042206 (+5.37%)\n", text)
        self.assertIn("Losers: ETH/USD $1,400.50 (-4.20%)", text)
        self.assertEqual(await alpaca.most_active_text(client),
                         "Most traded stocks by share volume today, as of 2026-11-12 10:00 ET: NVDA 346.5M shares "
                         "(4.4M trades)")
        self.assertEqual(api.requests[1].url.params["by"], "volume")

    async def test_splits(self):
        client, api = _client({"/v1/corporate-actions": {"corporate_actions": {
            "forward_splits": [{"id": "f1", "symbol": "AAPL", "old_rate": 1, "new_rate": 4, "ex_date": "2026-11-13"}],
            "reverse_splits": [{"id": "r1", "symbol": "ZZZ", "old_rate": 50, "new_rate": 1, "new_symbol": "ZZY",
                                "ex_date": "2026-11-14"}],
        }}}, [0.0])
        found = await client.splits(["AAPL", "ZZZ"], date(2026, 11, 1), TODAY)
        self.assertEqual([(s.symbol, s.new_symbol, s.ratio, s.ex_date) for s in found],
                         [("AAPL", "AAPL", Decimal(4), date(2026, 11, 13)),
                          ("ZZZ", "ZZY", Decimal("0.02"), date(2026, 11, 14))])
        self.assertEqual(api.requests[0].url.params["types"], "forward_split,reverse_split")
        self.assertEqual(await client.splits([], date(2026, 11, 1), TODAY), [])

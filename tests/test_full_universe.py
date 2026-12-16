import unittest
from dataclasses import replace
from decimal import Decimal

from bot.adaptive_paper import trial_config
from bot.full_universe import eligible, parse_tickers, parse_universe, shortlist


_NOW = 1_800_000_000_000
_CONFIG = trial_config(_NOW)


def _row(base="AAA", kind=1, minimum="5"):
    return {
        "symbol": base + "_USDT", "type": kind, "baseAsset": base, "quoteAsset": "USDT",
        "spotTradingEnable": 1, "permissions": ["SPOT"], "orderTypes": ["LIMIT"],
        "filters": [
            dict(filterType="PRICE_FILTER", minPrice="0.01", maxPrice="10000", tickSize="0.01"),
            dict(filterType="LOT_SIZE", minQty="0.001", maxQty="50000", stepSize="0.001"),
            dict(filterType="NOTIONAL", minNotional=minimum, maxNotional="100000"),
        ],
    }


def _pairs(*rows):
    return parse_universe({"code": 0, "data": {"list": list(rows)}})


def _quote(base="AAA", **values):
    return dict({
        "symbol": base + "USDT", "closeTime": _NOW, "lastPrice": "100", "priceChangePercent": "3.0",
        "quoteVolume": "1000000", "bidPrice": "99.99", "askPrice": "100", "bidQty": "5", "askQty": "6",
    }, **values)


class FullUniverseTests(unittest.TestCase):
    def test_directory_includes_disabled_and_over_budget_without_admitting_them(self):
        pairs = _pairs(
            _row("0G"), _row("币安人生"), _row("ATH", 3, "2"), _row("BIG", minimum="10"),
            dict(_row("OFF"), spotTradingEnable=0), dict(_row("MARGIN"), permissions=["MARGIN"]),
            dict(_row("DOGE"), quoteAsset="IDR"), _row("BAD?x"), _row("../X"), _row("OTHER", 9),
            dict(_row("MISS"), filters=[]), dict(_row("SWAP"), symbol="DIFFERENT_USDT"),
        )
        self.assertEqual(len(pairs), 9)
        self.assertEqual(pairs["币安人生/USDT"].symbol, "币安人生USDT")
        self.assertEqual(pairs["ATH/USDT"].kind, 3)
        self.assertEqual(
            {p.market for p in pairs.values() if eligible(p, _CONFIG.order_limit)},
            {"0G/USDT", "币安人生/USDT", "ATH/USDT"},
        )
        self.assertTrue(eligible(pairs["BIG/USDT"], Decimal(11)))

    def test_invalid_directory_and_duplicate_rows_fail_closed(self):
        for data in (None, {}, {"code": 1, "data": {"list": [_row()]}}, {"code": 0, "data": {"list": []}}):
            with self.assertRaises(ValueError):
                parse_universe(data)
        pairs = _pairs(_row(), _row(), _row("X"), _row("X", 3))
        self.assertTrue(all(pair.rules is None for pair in pairs.values()))
        self.assertEqual(parse_tickers([_quote(), _quote("X")], pairs, _NOW), {})

    def test_tickers_only_keep_fresh_unique_matching_main_listings(self):
        pairs = _pairs(_row(), _row("ATH", 3), _row("0G"))
        values = [_quote(), _quote("ATH"), _quote("NOLIST"), _quote("0G"), _quote("0G")]
        result = parse_tickers(values, pairs, _NOW)
        self.assertEqual(list(result), ["AAA/USDT"])
        self.assertEqual(result["AAA/USDT"].volume, Decimal("1000000"))
        for bad in (
            {"closeTime": _NOW - 90_001}, {"closeTime": _NOW + 2_001}, {"priceChangePercent": "NaN"},
            {"quoteVolume": "-1"}, {"bidPrice": "100.01"}, {"askQty": "0"}, {"bidQty": False},
            {"symbol": []}, {"lastPrice": "Infinity"},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(parse_tickers([_quote(**bad)], pairs, _NOW), {})
        with self.assertRaises(ValueError):
            parse_tickers({"data": values}, pairs, _NOW)

    def test_cost_lot_and_exit_depth_are_checked_before_shortlisting(self):
        pairs = _pairs(*[_row(x) for x in ("ASK", "BID", "WIDE", "TICK", "SELL", "AAA")], _row("BIG", minimum="10"))
        tickers = parse_tickers([
            _quote("ASK", askQty="0.001"), _quote("BID", bidQty="0.001"),
            _quote("WIDE", bidPrice="99"), _quote("TICK", askPrice="100.001"),
            _quote("SELL", askPrice="5000", bidPrice="4999.99"), _quote("BIG"), _quote(),
        ], pairs, _NOW)
        self.assertEqual(shortlist(tickers, pairs, _CONFIG, {}), ["AAA/USDT"])

    def test_top_twenty_ranking_is_stable_and_discounts_price_spikes(self):
        names = [f"C{i:02d}" for i in reversed(range(25))]
        pairs = _pairs(*[_row(x) for x in names])
        ticks = parse_tickers([_quote(x) for x in names], pairs, _NOW)
        self.assertEqual(shortlist(ticks, pairs, _CONFIG, {}), [f"C{i:02d}/USDT" for i in range(20)])
        previous = dict(ticks)
        for name, update in (
            ("C24", {"last": Decimal("101")}), ("C23", {"change_pct": Decimal("10")}),
            ("C22", {"volume": Decimal("2000000")}), ("C00", {"last": Decimal("105")}),
            ("C01", {"change_pct": Decimal("50")}),
        ):
            key = name + "/USDT"
            ticks[key] = replace(ticks[key], **update)
        result = shortlist(ticks, pairs, _CONFIG, previous)
        self.assertEqual(result[:3], ["C24/USDT", "C23/USDT", "C22/USDT"])
        self.assertNotIn("C00/USDT", result)
        self.assertNotIn("C01/USDT", result)

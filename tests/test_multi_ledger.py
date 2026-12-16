import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path

from bot.live_exchange import MarketSnapshot, OrderReport
from bot.live_store import LiveStore
from bot.live_worker import JAKARTA
from bot.multi_ledger import Ledger


_NOW = int(datetime(2026, 12, 17, 10, 0, 2, tzinfo=JAKARTA).timestamp()) * 1000
_NEXT = int(datetime(2026, 12, 18, 0, 0, 2, tzinfo=JAKARTA).timestamp()) * 1000
_FIRST, _SECOND = "DOGE/USDT", "ETH/USDT"
_BAR = 300_000


def _receipt(number, qty, quote, base="0", fee="0", status="filled"):
    return OrderReport(str(number), status, D(qty), D(quote), D(base), D(fee), True, True)


class MultiLedgerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "live.db"
        self.btc = LiveStore(self.path)
        self.btc.initialize()
        self.controls = self.btc.set_settings(True, D(8), _NOW - _BAR)
        self.ledger = Ledger(self.path)
        self.ledger.initialize()
        self.mark()

    def mark(self, now=_NOW, **values):
        bids = {key + "/USDT": D(price) for key, price in values.items()}
        return self.ledger.mark(now, bids, D(1))

    def buy(self, market=_FIRST, now=_NOW, quantity="7", bid="0.999", signal=None):
        return self.ledger.reserve(now, market, 1, "BUY", D(quantity), D(1), "BUY signal",
                                   self.btc.snapshot().revision, bid=D(bid),
                                   signal_ms=signal if signal is not None else now // _BAR * _BAR - 1)

    def sell(self, now=_NOW + 1000, quantity="6.9", price="1", market=_FIRST):
        return self.ledger.reserve(now, market, 1, "SELL", D(quantity), D(price), "Protective exit",
                                   self.btc.snapshot().revision)

    def enter(self):
        buy = self.buy()
        self.assertEqual(self.ledger.authorize(buy.client_id, _NOW), "allowed")
        self.ledger.settle(buy.client_id, _receipt(1, 7, 7), _NOW)

    def test_reservation_and_post_single_winner_across_workers_and_restarts(self):
        def reserve(name):
            try:
                return self.buy(name)
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            orders = list(filter(None, pool.map(reserve, (_FIRST, _SECOND))))
            self.assertEqual(len(orders), 1)
            order = orders[0]
            self.assertRegex(order.client_id, r"^706\d{15}$")
            states = list(pool.map(lambda _: self.ledger.authorize(order.client_id, _NOW), range(2)))
        self.assertCountEqual(states, ["allowed", "in_flight"])
        self.ledger = Ledger(self.path)
        self.ledger.initialize()
        self.assertEqual(self.ledger.authorize(order.client_id, _NOW), "in_flight")
        self.assertEqual(self.ledger.snapshot().pending.client_id, order.client_id)
        self.ledger.remember(order.client_id, "101")
        with self.assertRaises(ValueError):
            self.ledger.rejected(order.client_id, "stale response")
        with self.assertRaises(ValueError):
            self.ledger.settle(order.client_id, _receipt(102, 7, 7), _NOW)
        with self.assertRaises(ValueError):
            self.ledger.settle(order.client_id, OrderReport("101", "filled", D(7), D(7)), _NOW)
        self.assertIsNotNone(self.ledger.snapshot().pending)
        receipt = _receipt(101, 7, 7, "0.007", "0.014")
        self.ledger.settle(order.client_id, receipt, _NOW)
        self.ledger.settle(order.client_id, receipt, _NOW + 1)
        state = self.ledger.snapshot()
        self.assertEqual(state.holdings[order.market].quantity, D("6.993"))
        self.assertEqual(state.holdings[order.market].cost, D("7.014"))
        self.assertEqual(state.daily_buys, 1)
        self.assertEqual(self.btc.snapshot(), self.controls)
        self.assertIsNone(self.btc.pending_order())

    def test_stale_mark_signal_and_controls_never_authorize_buy(self):
        for kwargs in (dict(quantity="8"), dict(bid="0.95"), dict(now=_NOW + 16_000),
                       dict(signal=_NOW - 2), dict(signal=_NOW + 1), dict(market="DOGE/IDR")):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.buy(**kwargs)
        order = self.buy()
        self.btc.set_settings(True, D(8), _NOW + 1, buy_paused=True)
        self.assertEqual(self.ledger.authorize(order.client_id, _NOW + 2), "blocked")
        self.ledger.rejected(order.client_id, "Paused before POST")
        self.assertEqual(self.ledger.snapshot().daily_buys, 0)
        with self.assertRaises(ValueError):
            self.buy(_SECOND, _NOW + 3)
        self.btc.set_settings(True, D(6), _NOW + 4, buy_paused=False)
        self.mark(_NOW + _BAR)
        with self.assertRaises(ValueError):
            self.buy(now=_NOW + _BAR)
        order = self.buy(now=_NOW + _BAR, quantity="5")
        self.assertEqual(self.ledger.authorize(order.client_id, _NOW + _BAR + 10_000), "blocked")
        self.ledger.rejected(order.client_id, "Expired")
        with self.assertRaises(ValueError):
            self.buy(_SECOND, _NOW + _BAR, "5")

    def test_sell_ownership_and_cost_basis_after_partial_fill_and_restart(self):
        self.enter()
        self.assertIsNone(self.mark(_NOW, DOGE="1").peak_bid)
        self.assertEqual(self.mark(_NOW, DOGE="1.05").peak_bid, D("1.05"))
        self.assertEqual(self.mark(_NOW, DOGE="1.01").peak_bid, D("1.05"))
        self.btc.set_settings(True, D(8), _NOW + 1, buy_paused=True)
        for kwargs in (dict(quantity="7.01"), dict(market=_SECOND)):
            with self.assertRaises(ValueError):
                self.sell(**kwargs)
        self.ledger.latch_exit(_FIRST, "Time reached")
        order = self.sell()
        self.assertEqual(self.ledger.authorize(order.client_id, _NOW + 1001), "allowed")
        self.ledger.settle(order.client_id, _receipt(2, 3, "3.15", "0.003", "0.01", "expired"), _NOW + 1002)
        self.ledger = Ledger(self.path)
        self.ledger.initialize()
        state = self.ledger.snapshot()
        self.assertEqual((state.market, state.exit_reason), (_FIRST, "Time reached"))
        self.assertEqual(state.holdings[_FIRST].quantity, D("3.997"))
        self.assertEqual(state.holdings[_FIRST].cost, D("3.997"))
        self.assertEqual(state.realized, D("0.137"))
        order = self.sell(_NOW + 2000, quantity="3.95")
        self.ledger.settle(order.client_id, _receipt(3, "3.95", "3.95", fee="0.01"), _NOW + 2001)
        state = self.ledger.snapshot()
        self.assertIsNone(state.market)
        self.assertIsNone(state.exit_reason)
        self.assertEqual(state.holdings[_FIRST].quantity, D("0.047"))
        self.assertEqual(state.realized, D("0.127"))
        self.assertIsNone(self.ledger.report(_NOW + 2002)["daily_pnl_usdt"])
        with self.assertRaises(ValueError):
            self.mark(_NOW + 3000)
        self.mark(_NOW + 3001, DOGE="1")
        report = self.ledger.report(_NOW + 3002)
        self.assertEqual(D(report["daily_pnl_usdt"]), D("0.12653"))
        self.assertEqual(report["orders"][0]["commission_quote"], "0.01")
        self.assertEqual(report["holdings"][0]["market"], _FIRST)

    def test_loss_limit_latches_across_mark_recovery_and_exits(self):
        self.enter()
        self.assertTrue(self.mark(_NOW + 1, DOGE="0.83").halted)
        self.assertTrue(self.mark(_NOW + 2, DOGE="1").halted)
        order = self.sell()
        self.ledger.settle(order.client_id, _receipt(2, "6.9", "6.9"), _NOW + 1001)
        self.mark(_NOW + _BAR, DOGE="1")
        with self.assertRaises(ValueError):
            self.buy(_SECOND, _NOW + _BAR)
        self.assertFalse(self.mark(_NEXT, DOGE="1").halted)
        self.assertEqual(self.buy(_SECOND, _NEXT).market, _SECOND)

    def test_multi_quota_is_opt_in_audited_and_independent_of_btc(self):
        old = self.btc.set_settings(True, D(8), _NOW, max_daily_buy_orders=2, max_daily_loss=D(1))
        self.assertEqual(self.btc.snapshot(multi=True).max_daily_buy_orders, 2)
        unlimited = self.btc.set_settings(True, D(8), _NOW, max_daily_buy_orders=None,
                                          expected_revision=old.revision, multi=True)
        self.assertIsNone(unlimited.max_daily_buy_orders)
        self.assertEqual(self.btc.snapshot().max_daily_buy_orders, 2)
        self.assertEqual(unlimited.max_daily_loss, D(1))
        latest = self.btc.settings_history()[0]
        self.assertEqual((latest.before.max_daily_buy_orders, latest.after.max_daily_buy_orders), (2, None))
        for i in range(3):
            now = _NOW + i * _BAR
            if i:
                self.mark(now, DOGE="1")
            order = self.buy(now=now)
            self.assertEqual(self.ledger.authorize(order.client_id, now), "allowed")
            self.ledger.settle(order.client_id, _receipt(100 + i, 7, 7, fee="0.03"), now)
            self.assertEqual(self.ledger.snapshot(now).daily_buys, i + 1)
            self.mark(now + 1, DOGE="1")
            with self.assertRaises(ValueError):
                self.buy(_SECOND, now + 2)
            sale = self.sell(now + 1000, quantity="6.9" if not i else "7")
            self.ledger.settle(sale.client_id, _receipt(200 + i, sale.quantity, sale.quantity, fee="0.03"), now + 1001)
        now = _NOW + 3 * _BAR
        self.mark(now, DOGE="1")
        self.assertEqual(self.ledger.report(now)["daily_buys"], 3)
        self.assertLess(D(self.ledger.report(now)["daily_pnl_usdt"]), D("-0.17"))
        self.btc.set_settings(True, D(8), now, max_daily_buy_orders=3, multi=True)
        with self.assertRaises(ValueError):
            self.buy(now=now)
        self.btc.set_settings(True, D(8), now, max_daily_buy_orders=None, max_daily_loss=D("0.15"), multi=True)
        self.assertTrue(self.mark(now + 1, DOGE="1").halted)
        with self.assertRaises(ValueError):
            self.buy(now=now + 1)
        self.assertEqual(self.btc.snapshot().max_daily_buy_orders, 2)

    def test_legacy_fills_count_toward_daily_limit_and_pending_prevents_entry(self):
        legacy = self.btc.claim_order(side="BUY", candle_close=_NOW-10, created_ms=_NOW-5,
                                      price=D("1"), quantity=D("6"), expected_revision=self.controls.revision)
        with self.assertRaises(ValueError):
            self.buy()
        self.btc.settle_order(legacy.client_id, order_id="11", status="expired", executed_qty=D("0.1"),
                              executed_quote=D("0.1"), commission_base=D(0), commission_quote=D(0))
        self.enter()
        self.assertEqual(self.ledger.snapshot().daily_buys, 2)
        sell = self.sell()
        self.ledger.settle(sell.client_id, _receipt(2, "6.9", "6.9"), _NOW + 1001)
        self.mark(_NOW + _BAR, DOGE="1")
        with self.assertRaises(ValueError):
            self.buy(_SECOND, _NOW + _BAR)
        self.assertEqual(self.ledger.report(_NEXT)["daily_buys"], 0)
        self.assertEqual(self.btc.snapshot().quantity, D("0.1"))

    def test_partial_exit_dust_requires_confirmed_sale_and_actual_minimum(self):
        self.enter()
        book = MarketSnapshot(D(1), D("1.01"), D(7), D(0), D("0.01"), D("0.01"), None,
                              D("0.01"), D(5), None, quote_expires_ms=_NOW+10_000)
        with self.assertRaises(ValueError):
            self.ledger.close_dust(_FIRST, book)
        sell = self.sell()
        self.ledger.settle(sell.client_id, _receipt(2, "6.7", "6.7", status="expired"), _NOW + 1001)
        self.assertEqual(self.ledger.snapshot().market, _FIRST)
        self.ledger.close_dust(_FIRST, book)
        self.assertIsNone(self.ledger.snapshot().market)
        self.assertEqual(self.ledger.snapshot().holdings[_FIRST].quantity, D("0.3"))

    def test_untradeable_material_residual_is_still_a_managed_position(self):
        self.enter()
        sell = self.sell()
        self.ledger.settle(sell.client_id, _receipt(2, 3, 3, status="expired"), _NOW + 1001)
        book = MarketSnapshot(D(1), D("1.01"), D(7), D(0), D("0.01"), D("0.01"), None,
                              D("0.01"), D(5), None, quote_expires_ms=_NOW+10_000)
        with self.assertRaises(ValueError):
            self.ledger.close_dust(_FIRST, book)
        self.assertEqual(self.ledger.snapshot().market, _FIRST)

    def test_expired_unsent_only(self):
        buy = self.buy()
        self.assertFalse(self.ledger.cancel_unsent(buy.client_id, _NOW + 9999))
        self.assertTrue(self.ledger.cancel_unsent(buy.client_id, _NOW + 10000))
        self.assertFalse(self.ledger.cancel_unsent(buy.client_id, _NOW + 10001))
        self.mark(_NOW + _BAR)
        buy = self.buy(now=_NOW + _BAR)
        self.assertEqual(self.ledger.authorize(buy.client_id, _NOW + _BAR), "allowed")
        self.assertFalse(self.ledger.cancel_unsent(buy.client_id, _NOW + _BAR + 10001))
        self.assertEqual(self.ledger.snapshot().pending.client_id, buy.client_id)

    def _defer(self):
        buy = self.buy()
        self.ledger.remember(buy.client_id, "41")
        report = OrderReport("41", "filled", D(7), D(7), details_confirmed=True)
        self.ledger.defer_buy(buy.client_id, report, _NOW)
        self.ledger.defer_buy(buy.client_id, report, _NOW)
        self.ledger = Ledger(self.path)
        self.ledger.initialize()
        self.assertEqual(self.ledger.deferred().client_id, buy.client_id)
        state = self.ledger.snapshot()
        self.assertEqual(state.daily_buys, 1)
        self.assertIsNone(state.pending)
        self.assertEqual(state.holdings[_FIRST].quantity, D("6.93"))
        self.assertEqual(state.holdings[_FIRST].cost, D("7"))
        self.assertTrue(self.ledger.report(_NOW)["fee_pending"])
        return buy.client_id

    def test_defer_only_verified_matching_buy_and_finalize_once(self):
        order = self.buy()
        self.ledger.remember(order.client_id, "41")
        for report in (OrderReport("41", "filled", D(7), D(7)),
                       OrderReport("42", "filled", D(7), D(7), details_confirmed=True),
                       OrderReport("41", "filled", D(8), D(8), details_confirmed=True),
                       OrderReport("41", "expired", D(0), D(0), details_confirmed=True),
                       _receipt(41, 7, 7)):
            with self.assertRaises(ValueError):
                self.ledger.defer_buy(order.client_id, report, _NOW)
        self.assertIsNone(self.ledger.deferred())
        self.assertIsNotNone(self.ledger.snapshot().pending)
        provisional = OrderReport("41", "filled", D(7), D(7), details_confirmed=True)
        self.ledger.defer_buy(order.client_id, provisional, _NOW)
        for report in (provisional, _receipt(41, 7, 6), _receipt(42, 7, 7)):
            with self.assertRaises(ValueError):
                self.ledger.finalize_buy(order.client_id, report)
        receipt = _receipt(41, 7, 7, "0.007", "0.014")
        self.ledger.finalize_buy(order.client_id, receipt)
        self.ledger.finalize_buy(order.client_id, receipt)
        self.assertIsNone(self.ledger.deferred())
        self.assertFalse(self.ledger.report(_NOW)["fee_pending"])
        state = self.ledger.snapshot()
        self.assertEqual((state.market, state.daily_buys), (_FIRST, 1))
        self.assertEqual(state.holdings[_FIRST].quantity, D("6.993"))
        self.assertEqual(state.holdings[_FIRST].cost, D("7.014"))
        with self.assertRaises(ValueError):
            self.ledger.finalize_buy(order.client_id, _receipt(41, 7, 7))

    def test_deferred_buy_after_protective_sell_replays_fees_and_basis(self):
        client_id = self._defer()
        with self.assertRaises(ValueError):
            self.sell(quantity="6.9")
        order = self.sell(quantity="6.8")
        final = _receipt(41, 7, 7, "0.007", "0.014")
        with self.assertRaises(ValueError):
            self.ledger.finalize_buy(client_id, final)
        self.ledger.settle(order.client_id, _receipt(42, "6.8", "6.8", fee="0.01"), _NOW + 1001)
        self.assertIsNone(self.mark(_NOW + _BAR, DOGE=1).market)
        with self.assertRaises(ValueError):
            self.buy(_SECOND, _NOW + _BAR)
        self.ledger = Ledger(self.path)
        self.ledger.finalize_buy(client_id, final)
        state = self.ledger.snapshot()
        basis = D("7.014") * D("6.8") / D("6.993")
        self.assertIsNone(state.market)
        self.assertEqual(state.holdings[_FIRST].quantity, D("0.193"))
        self.assertEqual(state.holdings[_FIRST].cost, D("7.014") - basis)
        self.assertEqual(state.realized, D("6.79") - basis)
        self.assertEqual(D(self.ledger.report(_NOW + _BAR)["orders"][0]["realized_usdt"]), state.realized)
        with self.assertRaises(ValueError):
            self.buy(_SECOND, _NOW + _BAR)
        self.mark(_NOW + _BAR, DOGE=1)
        self.assertEqual(self.buy(_SECOND, _NOW + _BAR).market, _SECOND)

    def test_deferred_correction_across_midnight_is_not_a_gain(self):
        client_id = self._defer()
        self.mark(_NEXT, DOGE=1)
        self.ledger.finalize_buy(client_id, _receipt(41, 7, 7, "0.007", "0.014"))
        state = self.mark(_NEXT + 1, DOGE=1)
        self.assertEqual(state.daily_ref, state.equity)
        self.assertEqual(state.daily_buys, 0)

    def test_missing_dust_does_not_rebase_or_disable_protection(self):
        self.enter()
        sell = self.sell()
        self.ledger.settle(sell.client_id, _receipt(2, "6.9", "6.9"), _NOW + 1001)
        self.mark(_NOW + _BAR, DOGE=1)
        buy = self.buy(_SECOND, _NOW + _BAR)
        self.ledger.settle(buy.client_id, _receipt(3, 7, 7), _NOW + _BAR)
        with self.assertRaises(ValueError):
            self.ledger.mark_partial(_NEXT, {_FIRST: D(1)}, D(1))
        state = self.ledger.mark_partial(_NEXT, {_SECOND: D("1.1")}, D(1))
        self.assertEqual(state.day, "2026-12-17")
        self.assertIsNone(state.equity)
        self.assertEqual(state.peak_bid, D("1.1"))
        self.assertTrue(self.ledger.mark_partial(_NEXT + 1, {_SECOND: D("0.8")}, D(1)).halted)
        self.assertEqual(self.sell(now=_NEXT + 2, market=_SECOND).market, _SECOND)

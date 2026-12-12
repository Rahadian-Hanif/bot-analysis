import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from threading import Barrier

from bot.live_entry_cost import estimate_entry_cost
from bot.live_execution import record_execution_result
from bot.live_store import (
    _DECISION_SCHEMA, _ORDER_SCHEMA, _STATE_SCHEMA, LiveDecision, LiveSettingsConflict, LiveStopState, LiveStore,
)


class LiveStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "live.db"
        self.store = LiveStore(self.path)
        self.store.initialize()

    def claim(self, candle_close=101, *, side="BUY", quantity="0.25", price="20"):
        return self.store.claim_order(
            side=side,
            candle_close=candle_close,
            price=Decimal(price),
            quantity=Decimal(quantity),
            expected_revision=self.store.snapshot().revision,
            created_ms=200,
        )

    def settle(self, client_id, *, order_id="1", status="filled", qty="0.25", quote="5", base="0", fee="0"):
        self.store.settle_order(
            client_id,
            order_id=order_id,
            status=status,
            executed_qty=Decimal(qty),
            executed_quote=Decimal(quote),
            commission_base=Decimal(base),
            commission_quote=Decimal(fee),
        )

    def test_journal_snapshot_reads_order_reason_and_last_fill_in_ledger_order(self):
        self.store.set_settings(True, Decimal("8"), 100)
        entry_cost = estimate_entry_cost(
            bid=Decimal("19.99"), ask=Decimal("20"), fee_rate=Decimal("0.004044"),
            slippage=Decimal("0.001"), max_rise_bps=Decimal("120"),
        )
        buy = self.store.claim_order(
            side="BUY", candle_close=101, price=Decimal("20"), quantity=Decimal("0.25"),
            expected_revision=self.store.snapshot().revision, created_ms=200,
            decision=LiveDecision(101, "BUY", "BUY", "Sinyal BUY lolos pemeriksaan.", entry_cost=entry_cost),
        )
        self.settle(buy.client_id)
        record_execution_result(self.path, client_id=buy.client_id, last_fill_ms=220)
        state = self.store.snapshot()
        sell = self.store.claim_order(
            side="SELL", candle_close=230, price=Decimal("19"), quantity=Decimal("0.1"),
            expected_revision=state.revision, created_ms=230,
            expected_position=(state.quantity, state.entry_cost, state.realized_pnl), stop_trigger_price=Decimal("19"),
        )
        self.settle(sell.client_id, order_id="2", status="expired", qty="0.05", quote="0.95")
        final_state = self.store.snapshot()
        snapshot, rows = self.store.journal_snapshot()
        self.assertEqual(snapshot, final_state)
        self.assertEqual([(order.client_id, reason, filled_ms) for order, reason, filled_ms in rows], [
            (buy.client_id, "Sinyal BUY lolos pemeriksaan.", 220),
            (sell.client_id, "Ambang stop-loss intrakandle tercapai.", None),
        ])
        self.assertEqual(rows[1][0].executed_qty, Decimal("0.05"))
        self.assertEqual(self.store.fill_history_snapshot(), (snapshot, rows, {buy.client_id: entry_cost.spread_bps}))
        self.assertEqual(self.store.snapshot(), final_state)

    def test_defaults_and_stale_settings_cannot_reenable_trading(self):
        initial = self.store.snapshot()
        self.assertFalse(initial.enabled)
        self.assertEqual(initial.order_limit, Decimal("8"))
        enabled = self.store.set_settings(True, Decimal("8"), 100, expected_revision=initial.revision)
        self.assertEqual(enabled.enabled_since_ms, 100)
        self.assertIsNone(self.claim(100))
        paused = self.store.set_settings(False, Decimal("8"), 200, expected_revision=enabled.revision)

        with self.assertRaises(LiveSettingsConflict):
            self.store.set_settings(True, Decimal("9"), 300, expected_revision=enabled.revision)
        self.assertEqual(self.store.snapshot(), paused)
        self.assertIsNone(self.claim(101))

    def test_pausing_buys_preserves_sells_and_resume_requires_a_fresh_candle(self):
        self.store.set_settings(True, Decimal("8"), 100)
        buy = self.claim(101)
        self.settle(buy.client_id)
        paused = self.store.set_settings(True, Decimal("8"), 110, buy_paused=True, actor="admin")
        self.store = LiveStore(self.path)
        self.store.initialize()
        self.assertEqual(self.store.snapshot(), paused)
        self.assertIsNone(self.claim(111))
        with closing(sqlite3.connect(self.path)) as connection, connection:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "BUY is paused"):
                connection.execute(
                    "INSERT INTO live_orders (client_id, candle_close, created_ms, side, price, quantity) "
                    "VALUES ('legacy', 112, 200, 'BUY', '20', '0.1')"
                )
        sell = self.claim(111, side="SELL", quantity="0.1")
        self.assertIsNotNone(sell)
        self.settle(sell.client_id, order_id="2", qty="0.1", quote="2")

        resumed = self.store.set_settings(True, Decimal("8"), 160, buy_paused=False, actor="admin")
        self.assertEqual(resumed.buy_resumed_since_ms, 160)
        self.assertIsNone(self.claim(159))
        self.assertIsNone(self.claim(160))
        self.assertIsNotNone(self.claim(161))

    def test_settings_audit_persists_exact_values_and_ignores_noop_or_conflict(self):
        active = self.store.set_settings(True, Decimal("8"), 100, actor="hanif")
        paused = self.store.set_settings(
            True, Decimal("7.12345678"), 120, expected_revision=active.revision, max_daily_loss=Decimal("0.500001"),
            max_daily_buy_orders=0, buy_paused=True, actor="hanif",
        )
        self.assertEqual(self.store.set_settings(True, Decimal("7.12345678"), 121, actor="hanif"), paused)
        with self.assertRaises(LiveSettingsConflict):
            self.store.set_settings(False, Decimal("8"), 125, expected_revision=active.revision, actor="hanif")
        history = LiveStore(self.path).settings_history()
        self.assertEqual([event.revision for event in history], [paused.revision, active.revision])
        self.assertEqual((history[0].actor, history[0].changed_ms), ("hanif", 120))
        self.assertEqual(history[0].before, history[1].after)
        self.assertEqual(history[0].before.order_limit_usdt, Decimal("8"))
        self.assertEqual(history[0].after.order_limit_usdt, Decimal("7.12345678"))
        self.assertEqual(history[0].after.max_daily_loss_usdt, Decimal("0.500001"))
        self.assertEqual(history[0].after.max_daily_buy_orders, 0)
        self.assertTrue(history[0].after.buy_paused)
        self.assertEqual(LiveStore(self.path).settings_history(1), [history[0]])

    def authorize(self, order, revision):
        return self.store.authorize_submission(
            order, 205, expected_revision=revision, fee_rate=Decimal("0.004044"),
            fee_reserve=Decimal("0.01"), signal_ms=order.candle_close,
        )

    def test_submission_fence_rejects_unsent_buy_but_preserves_an_armed_order(self):
        enabled = self.store.set_settings(True, Decimal("8"), 100)
        first = self.claim(101)
        self.store.set_settings(True, Decimal("8"), 150, buy_paused=True)
        self.assertEqual(self.authorize(first, enabled.revision), "blocked")
        self.assertTrue(self.store.reject_unsent_order(first.client_id))
        self.assertIsNone(self.store.pending_order())

        resumed = self.store.set_settings(True, Decimal("8"), 160, buy_paused=False)
        second = self.claim(161)
        self.assertEqual(self.authorize(second, resumed.revision), "allowed")
        self.store.set_settings(True, Decimal("8"), 206, buy_paused=True)
        self.assertEqual(self.authorize(second, resumed.revision), "in_flight")
        self.assertFalse(self.store.reject_unsent_order(second.client_id))
        self.assertEqual(self.store.pending_order(), second)

    def test_submission_fence_accounts_for_the_fee_allowance(self):
        active = self.store.set_settings(True, Decimal("8"), 100)
        order = self.claim(101, price="32")
        self.assertIsNotNone(order)
        self.assertEqual(self.authorize(order, active.revision), "blocked")
        self.assertEqual(self.store.recent_orders()[0].status, "rejected")

    def test_api_and_worker_can_initialize_a_fresh_database_at_the_same_time(self):
        start = Barrier(2, timeout=5)
        path = self.path.parent / "concurrent-start.db"

        def initialize():
            start.wait()
            store = LiveStore(path)
            store.initialize()
            return store.snapshot()

        with ThreadPoolExecutor(max_workers=2) as pool:
            initializers = [pool.submit(initialize) for _ in range(2)]
            for job in initializers:
                state = job.result(timeout=6)
                self.assertFalse(state.enabled)
                self.assertEqual(state.order_limit, Decimal("8"))

    def test_risk_migration_preserves_existing_live_state_and_fill(self):
        path = self.path.parent / "pre-risk.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(_STATE_SCHEMA)
            connection.execute(_ORDER_SCHEMA)
            connection.execute(
                """
                INSERT INTO live_state (id, enabled, order_limit, revision, quantity, entry_cost)
                VALUES (1, 1, '8', 7, '0.25', '5')
                """
            )
            connection.execute(
                """
                INSERT INTO live_orders (client_id, candle_close, created_ms, side, price, quantity,
                                         order_id, status, executed_qty, executed_quote)
                VALUES ('aris-live-btc-100', 100, 200, 'BUY', '20', '0.25', '1', 'filled', '0.25', '5')
                """
            )
        store = LiveStore(path)
        store.initialize()
        state = store.snapshot()
        self.assertTrue(state.enabled)
        self.assertEqual(state.order_limit, Decimal("8"))
        self.assertEqual(state.revision, 7)
        self.assertEqual(state.quantity, Decimal("0.25"))
        self.assertEqual(state.daily_loss_limit(Decimal("30")), Decimal("30"))
        self.assertIsNone(state.max_daily_buy_orders)
        self.assertEqual(store.daily_buy_orders(200), 1)
        self.assertEqual(store.recent_orders()[0].client_id, "aris-live-btc-100")

    def test_entry_cost_migration_keeps_an_existing_decision(self):
        path = self.path.parent / "before-entry-cost.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(_DECISION_SCHEMA)
            connection.execute("INSERT INTO live_decisions VALUES (101, 'BUY', 'SKIP', 'saldo')")
        store = LiveStore(path)
        store.initialize()
        self.assertEqual(store.recent_decisions(), [LiveDecision(101, "BUY", "SKIP", "saldo")])

    def test_entry_cost_follows_the_mutable_buy_decision_and_locks_with_its_order(self):
        first = self.entry_cost("19.80")
        second = self.entry_cost("19.99")
        self.store.record_decision(LiveDecision(101, "BUY", "SKIP", "biaya", first))
        self.store.record_decision(LiveDecision(101, "BUY", "SKIP", "biaya", second))
        self.store = LiveStore(self.path)
        self.store.initialize()
        self.store.record_decision(LiveDecision(101, "BUY", "SKIP", "harga tertunda"))
        self.assertEqual(self.store.recent_decisions(), [LiveDecision(101, "BUY", "SKIP", "harga tertunda", second)])

        state = self.store.set_settings(True, Decimal("8"), 100)
        decision = LiveDecision(101, "BUY", "BUY", "lolos", second)
        order = self.store.claim_order(
            side="BUY", candle_close=101, price=second.ask, quantity=Decimal("0.25"),
            expected_revision=state.revision, created_ms=200, decision=decision,
        )
        self.assertIsNotNone(order)
        self.store.record_decision(LiveDecision(101, "BUY", "SKIP", "biaya", first))
        self.assertEqual(self.store.recent_decisions(), [decision])

    def test_entry_cost_is_not_carried_to_a_different_signal(self):
        self.store.record_decision(LiveDecision(101, "BUY", "SKIP", "biaya", self.entry_cost("19.80")))
        decision = LiveDecision(101, "SELL", "SKIP", "posisi belum memenuhi minimum")
        self.store.record_decision(decision)
        self.assertEqual(self.store.recent_decisions(), [decision])

    def entry_cost(self, bid):
        return estimate_entry_cost(
            bid=Decimal(bid), ask=Decimal("20"), fee_rate=Decimal("0.004044"), slippage=Decimal("0.001"),
            max_rise_bps=Decimal("120"),
        )

    def test_concurrent_claim_has_one_winner_and_unknown_order_survives_restart(self):
        self.store.set_settings(True, Decimal("8"), 100)
        barrier = Barrier(2, timeout=5)

        def compete(candle_close):
            barrier.wait()
            return self.claim(candle_close)

        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = [order for order in pool.map(compete, (101, 102)) if order]
        self.assertEqual(len(winners), 1)
        order = winners[0]
        self.assertRegex(order.client_id, r"^[1-9][0-9]{17}$")
        restarted = LiveStore(self.path)
        restarted.initialize()
        self.store = restarted

        self.assertEqual(restarted.pending_order(), order)
        self.assertIsNone(self.claim(103))
        self.settle(order.client_id, order_id=None, status="rejected", qty="0", quote="0")
        self.assertIsNone(self.claim(order.candle_close))
        new_order = self.claim(103)
        self.assertIsNotNone(new_order)
        self.assertNotEqual(new_order.client_id, order.client_id)

    def test_deferred_buy_fee_accounting_preserves_protection_and_exact_final_state(self):
        baseline = self.store.set_settings(True, Decimal("8"), 100)
        buy = self.claim()
        receipt = {
            "order_id": "1", "status": "filled", "executed_qty": Decimal("0.25"), "executed_quote": Decimal("5"),
        }
        fee_reserve = Decimal("0.01")
        self.store.defer_buy_fees(buy.client_id, **receipt)
        self.store.defer_buy_fees(buy.client_id, **receipt)
        self.assertIsNone(self.store.pending_order())
        self.assertEqual(self.store.snapshot(), baseline)
        self.assertTrue(self.store.deferred_buy().fee_accounting_pending)
        self.assertEqual(self.store.deferred_buy().executed_qty, Decimal("0.25"))
        self.assertIsNone(self.claim(102))

        self.store = LiveStore(self.path)
        self.store.initialize()
        protective = self.store.protective_state(fee_reserve)
        self.assertEqual(protective.quantity, Decimal("0.2475"))
        self.assertEqual(protective.entry_cost, Decimal("5.05"))
        sell_args = {
            "side": "SELL", "candle_close": 90_000, "price": Decimal("20"), "expected_revision": baseline.revision,
            "created_ms": 90_000, "expected_position": (protective.quantity, protective.entry_cost, protective.realized_pnl),
            "stop_trigger_price": Decimal("21"),
        }
        self.assertIsNone(self.store.claim_order(quantity=Decimal("0.2"), **sell_args))
        self.assertIsNone(self.store.claim_order(
            quantity=Decimal("0.2"), deferred_buy_id="not-the-buy", fee_reserve=fee_reserve, **sell_args,
        ))
        self.assertIsNone(self.store.claim_order(
            quantity=Decimal("0.247"), deferred_buy_id=buy.client_id, fee_reserve=fee_reserve, **sell_args,
        ))
        sell = self.store.claim_order(
            quantity=Decimal("0.2"), deferred_buy_id=buy.client_id, fee_reserve=fee_reserve, **sell_args,
        )
        self.assertTrue(sell.fee_accounting_pending)
        self.assertEqual(self.store.pending_order(), sell)

        fees = {"commission_base": Decimal("0.003"), "commission_quote": Decimal("0.02")}
        with self.assertRaisesRegex(ValueError, "SELL still awaits"):
            self.store.finalize_deferred_buy_fees(buy.client_id, **receipt, **fees)
        self.settle(sell.client_id, order_id="2", status="expired", qty="0.1", quote="2.40", base="0.001", fee="0.01")
        self.assertIsNone(self.store.pending_order())
        self.assertEqual(self.store.snapshot(), baseline)
        self.assertEqual(self.store.protective_state(fee_reserve).quantity, Decimal("0.1465"))
        self.assertTrue(all(order.fee_accounting_pending for order in self.store.recent_orders()))
        outstanding = self.store.orders_after(None, initial_created_since=100_001)
        self.assertEqual([order.client_id for order in outstanding], [buy.client_id, sell.client_id])
        self.assertEqual(self.store.daily_buy_orders(100_000), 1)

        self.store = LiveStore(self.path)
        self.store.initialize()
        self.store.finalize_deferred_buy_fees(buy.client_id, **receipt, **fees)
        final = self.store.snapshot()
        cost_sold = Decimal("5.02") * Decimal("0.101") / Decimal("0.247")
        self.assertEqual(final.quantity, Decimal("0.146"))
        self.assertEqual(final.entry_cost, Decimal("5.02") - cost_sold)
        self.assertEqual(final.realized_pnl, Decimal("2.39") - cost_sold)
        self.assertEqual(self.store.protective_state(fee_reserve), final)
        self.assertIsNone(self.store.deferred_buy())
        self.assertFalse(any(order.fee_accounting_pending for order in self.store.recent_orders()))
        self.assertEqual(self.store.orders_after(None, initial_created_since=100_001), [])

        self.store.finalize_deferred_buy_fees(buy.client_id, **receipt, **fees)
        self.assertEqual(self.store.snapshot(), final)
        with self.assertRaisesRegex(ValueError, "contradict the finalized BUY"):
            self.store.finalize_deferred_buy_fees(
                buy.client_id, **receipt, commission_base=Decimal("0"), commission_quote=Decimal("0"),
            )

    def test_deferred_buy_requires_a_matching_terminal_positive_fill(self):
        self.store.set_settings(True, Decimal("8"), 100)
        buy = self.claim()
        self.store.remember_order_id(buy.client_id, "1")
        for order_id, status, qty in (
            ("2", "filled", "0.25"), ("1", "filled", "0.2"), ("1", "pending", "0.25"),
            ("1", "filled", "0"), ("1", "expired", "0.3"),
        ):
            with self.subTest(order_id=order_id, status=status, qty=qty), self.assertRaises(ValueError):
                self.store.defer_buy_fees(
                    buy.client_id, order_id=order_id, status=status, executed_qty=Decimal(qty), executed_quote=Decimal("5"),
                )
        self.assertEqual(self.store.pending_order().client_id, buy.client_id)
        self.assertIsNone(self.store.deferred_buy())

    def test_active_deferral_fences_legacy_order_inserts_and_position_writes(self):
        baseline = self.store.set_settings(True, Decimal("8"), 100)
        buy = self.claim()
        receipt = {
            "order_id": "1", "status": "filled", "executed_qty": Decimal("0.25"), "executed_quote": Decimal("5"),
        }
        self.store.defer_buy_fees(buy.client_id, **receipt)

        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            insert = """
                INSERT INTO live_orders (client_id, side, candle_close, created_ms, price, quantity)
                VALUES (?, ?, ?, ?, '20', '0.1')
            """
            for side in ("BUY", "SELL"):
                with self.subTest(side=side), self.assertRaisesRegex(sqlite3.IntegrityError, "linked protective"):
                    connection.execute(insert, ("legacy-worker", side, 90_000, 90_000))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Position accounting is deferred"):
                connection.execute("UPDATE live_state SET quantity = '1', entry_cost = '1', realized_pnl = '1'")

            connection.execute(
                "INSERT INTO live_deferred_sell_orders (client_id, buy_client_id) VALUES ('linked-stop', ?)",
                (buy.client_id,),
            )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "linked protective"):
                connection.execute(insert, ("linked-stop", "SELL", 90_001, 90_002))
            connection.execute(insert, ("linked-stop", "SELL", 90_002, 90_002))

        self.assertEqual(self.store.snapshot(), baseline)
        self.assertEqual(self.store.pending_order().client_id, "linked-stop")
        self.assertTrue(self.store.pending_order().fee_accounting_pending)

    def test_missing_order_recovery_requires_two_checks_and_preserves_the_audit_after_restart(self):
        before = self.store.set_settings(True, Decimal("8"), 100)
        order = self.claim()
        self.store.note_uncertain_submission(order.client_id, http_status=504, exchange_code=-1007)
        recovery = {"grace_ms": 1_000, "min_confirmation_interval_ms": 300}
        self.assertFalse(self.store.confirm_missing_order(order.client_id, 1_199, **recovery))
        self.assertIsNone(self.store.pending_order().first_missing_ms)
        self.assertFalse(self.store.confirm_missing_order(order.client_id, 1_200, **recovery))
        self.assertEqual(self.store.pending_order().first_missing_ms, 1_200)

        self.store = LiveStore(self.path)
        self.store.initialize()
        self.assertFalse(self.store.confirm_missing_order(order.client_id, 1_499, **recovery))
        start = Barrier(2, timeout=5)

        def confirm():
            start.wait()
            return self.store.confirm_missing_order(order.client_id, 1_500, **recovery)

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(confirm) for _ in range(2)]
            self.assertCountEqual([attempt.result(timeout=6) for attempt in attempts], [True, False])

        self.assertIsNone(self.store.pending_order())
        self.assertEqual(self.store.snapshot(), before)
        self.assertEqual(self.store.daily_buy_orders(1_500), 0)
        closed = self.store.recent_orders()[0]
        self.assertEqual(closed.status, "closed_without_record")
        self.assertEqual((closed.first_missing_ms, closed.closed_without_record_ms), (1_200, 1_500))
        self.assertEqual((closed.submission_http_status, closed.submission_exchange_code), (504, -1007))
        self.assertEqual(self.store.orders_after(None, initial_created_since=1_300), [closed])
        self.assertEqual(self.store.orders_after(100, initial_created_since=1_300), [closed])
        self.store.clear_missing_order_observation(order.client_id)
        self.store.note_uncertain_submission(order.client_id, http_status=200, exchange_code=1)
        self.assertEqual(self.store.recent_orders()[0], closed)
        self.assertIsNone(self.claim(order.candle_close))
        self.assertIsNotNone(self.claim(103))

    def test_inconclusive_check_resets_evidence_and_known_order_id_blocks_local_closure(self):
        self.store.set_settings(True, Decimal("8"), 100)
        order = self.claim()
        recovery = {"grace_ms": 500, "min_confirmation_interval_ms": 200}
        self.assertFalse(self.store.confirm_missing_order(order.client_id, 700, **recovery))
        self.store.clear_missing_order_observation(order.client_id)
        self.assertIsNone(self.store.pending_order().first_missing_ms)
        self.assertFalse(self.store.confirm_missing_order(order.client_id, 900, **recovery))
        self.store.remember_order_id(order.client_id, "123")
        self.assertFalse(self.store.confirm_missing_order(order.client_id, 1_100, **recovery))
        self.assertIsNone(self.store.pending_order().first_missing_ms)
        self.settle(order.client_id, order_id="123", status="canceled", qty="0", quote="0")
        self.assertEqual(self.store.recent_orders()[0].status, "canceled")

    def test_actual_fills_fees_and_partial_ioc_accounting_are_applied_once(self):
        self.store.set_settings(True, Decimal("8"), 100)
        buy = self.claim()
        self.settle(buy.client_id, base="0.01", fee="0.04")
        after_buy = self.store.snapshot()
        self.assertEqual(after_buy.quantity, Decimal("0.24"))
        self.assertEqual(after_buy.entry_cost, Decimal("5.04"))
        self.settle(buy.client_id, base="0.01", fee="0.04")
        self.assertEqual(self.store.snapshot(), after_buy)

        sell = self.claim(102, side="SELL", quantity="0.10", price="40")
        self.store.remember_order_id(sell.client_id, "2")
        self.settle(sell.client_id, order_id="2", status="expired", qty="0.09", quote="3.6", base="0.01", fee="0.02")
        after_sell = self.store.snapshot()
        self.assertEqual(after_sell.quantity, Decimal("0.14"))
        self.assertEqual(after_sell.entry_cost, Decimal("2.94"))
        self.assertEqual(after_sell.realized_pnl, Decimal("1.48"))
        self.assertIsNone(self.store.pending_order())
        self.assertEqual([order.status for order in self.store.recent_orders()], ["expired", "filled"])

    def test_stop_status_updates_prices_but_only_new_alerts_survive_restart(self):
        self.assertIsNone(self.store.stop_status())
        self.assertEqual(self.store.stop_events_after(0), [])
        threshold = Decimal("19.50")
        for state in (
            LiveStopState("shadow", "watching", "Memantau stop-loss.", 1_001, Decimal("20"), threshold),
            LiveStopState("shadow", "triggered", "Ambang stop-loss tercapai.", 1_002, Decimal("19.40"), threshold),
            LiveStopState("shadow", "triggered", "Ambang stop-loss tercapai.", 1_004, Decimal("19.30"), threshold),
            LiveStopState("active", "blocked", "Data kedaluwarsa.", 1_003, None, threshold),
        ):
            self.store.record_stop_status(state)

        restarted = LiveStore(self.path)
        restarted.initialize()
        latest = restarted.stop_status()
        self.assertEqual((latest.status, latest.checked_ms, latest.bid), ("triggered", 1_004, Decimal("19.30")))
        alerts = restarted.stop_events_after(0)
        self.assertEqual([(event.status, event.checked_ms, event.bid) for event in alerts], [
            ("triggered", 1_002, Decimal("19.40")),
        ])

        restarted.record_stop_status(LiveStopState("active", "blocked", "Data kedaluwarsa.", 1_005, None, threshold))
        restarted.record_stop_status(LiveStopState("active", "blocked", "Saldo berbeda.", 1_006, None, threshold))
        new_alerts = restarted.stop_events_after(alerts[0].event_id, limit=1)
        self.assertEqual([(event.mode, event.status, event.message) for event in new_alerts], [
            ("active", "blocked", "Data kedaluwarsa."),
        ])
        self.assertEqual(restarted.stop_status().message, "Saldo berbeda.")
        self.assertEqual(restarted.stop_events_after(new_alerts[0].event_id)[0].message, "Saldo berbeda.")

    def test_protective_claim_survives_restart_and_cooldown_covers_partial_ioc(self):
        self.store.set_settings(True, Decimal("8"), 100)
        buy = self.claim()
        self.settle(buy.client_id)
        self.assertIsNone(self.store.recent_orders()[0].stop_trigger_price)
        trigger = Decimal("19.40")

        def claim_stop(created_ms, quantity="0.20"):
            state = self.store.snapshot()
            return self.store.claim_order(
                side="SELL", candle_close=created_ms, price=Decimal("19.25"), quantity=Decimal(quantity),
                expected_revision=state.revision, created_ms=created_ms,
                expected_position=(state.quantity, state.entry_cost, state.realized_pnl), stop_trigger_price=trigger,
            )

        sell = claim_stop(1_000)
        self.assertEqual(sell.stop_trigger_price, trigger)
        self.store = LiveStore(self.path)
        self.store.initialize()
        self.assertEqual(self.store.pending_order(), sell)
        self.assertIsNone(claim_stop(62_000))
        self.settle(sell.client_id, order_id="2", status="expired", qty="0.09", quote="1.7325")
        self.assertEqual(self.store.snapshot().quantity, Decimal("0.16"))
        self.assertIsNone(claim_stop(60_999, quantity="0.10"))
        self.assertIsNone(claim_stop(61_000, quantity="0.20"))
        resized = claim_stop(61_000, quantity="0.15")
        self.assertEqual(resized.stop_trigger_price, trigger)
        self.assertEqual(resized.quantity, Decimal("0.15"))
        self.assertNotEqual(resized.client_id, sell.client_id)
        self.assertEqual(self.store.recent_decisions(), [])

    def test_reconciled_buy_fees_update_position_once_and_preserve_the_old_fees(self):
        self.store.set_settings(True, Decimal("8"), 100)
        buy = self.claim(quantity="0.00016", price="47493.04")
        self.settle(buy.client_id, order_id="935074420", qty="0.00016", quote="7.5988864", base="0.00000058")
        amounts = {
            "order_id": "935074420",
            "executed_qty": Decimal("0.00016"),
            "executed_quote": Decimal("7.5988864"),
            "previous_commission_base": Decimal("0.00000058"),
            "previous_commission_quote": Decimal("0"),
            "commission_base": Decimal("0.00000065"),
            "commission_quote": Decimal("0"),
            "expected_position": (Decimal("0.00015942"), Decimal("7.5988864"), Decimal("0")),
        }
        self.assertTrue(self.store.reconcile_filled_buy_fees(buy.client_id, **amounts, reconciled_ms=250))
        self.store = LiveStore(self.path)
        self.store.initialize()
        self.assertFalse(self.store.reconcile_filled_buy_fees(buy.client_id, **amounts, reconciled_ms=350))
        state = self.store.snapshot()
        self.assertEqual((state.quantity, state.entry_cost, state.realized_pnl), (
            Decimal("0.00015935"), Decimal("7.5988864"), Decimal("0"),
        ))
        reconciled = self.store.recent_orders()[0]
        self.assertEqual((reconciled.order_id, reconciled.status, reconciled.commission_base), (
            "935074420", "filled", Decimal("0.00000065"),
        ))
        with closing(sqlite3.connect(self.path)) as connection:
            correction = connection.execute(
                "SELECT reconciled_ms, previous_commission_base, commission_base FROM live_buy_fee_corrections"
            ).fetchone()
        self.assertEqual((correction[0], Decimal(correction[1]), Decimal(correction[2])), (
            250, Decimal("0.00000058"), Decimal("0.00000065"),
        ))

    def test_fee_reconciliation_rejects_inconsistent_receipts_and_new_reservations(self):
        self.store.set_settings(True, Decimal("8"), 100)
        buy = self.claim()
        self.settle(buy.client_id, base="0.01", fee="0.04")
        amounts = {
            "order_id": "1",
            "executed_qty": Decimal("0.25"),
            "executed_quote": Decimal("5"),
            "previous_commission_base": Decimal("0.01"),
            "previous_commission_quote": Decimal("0.04"),
            "commission_base": Decimal("0.02"),
            "commission_quote": Decimal("0.05"),
            "expected_position": (Decimal("0.24"), Decimal("5.04"), Decimal("0")),
            "reconciled_ms": 250,
        }
        with self.assertRaisesRegex(ValueError, "confirmed fill"):
            self.store.reconcile_filled_buy_fees(buy.client_id, **{**amounts, "order_id": "2"})
        with self.assertRaisesRegex(ValueError, "position changed"):
            self.store.reconcile_filled_buy_fees(buy.client_id, **{
                **amounts, "expected_position": (Decimal("0.25"), Decimal("5.04"), Decimal("0")),
            })
        sell = self.claim(102, side="SELL", quantity="0.10", price="50")
        with self.assertRaisesRegex(ValueError, "latest order changed"):
            self.store.reconcile_filled_buy_fees(buy.client_id, **amounts)
        self.assertEqual(self.store.pending_order(), sell)
        state = self.store.snapshot()
        self.assertEqual((state.quantity, state.entry_cost, state.realized_pnl), amounts["expected_position"])
        self.assertEqual(self.store.recent_orders()[1].commission_base, Decimal("0.01"))

    def test_oversell_and_wrong_exchange_id_keep_reservation_unresolved(self):
        self.store.set_settings(True, Decimal("8"), 100)
        buy = self.claim()
        self.settle(buy.client_id)
        self.assertIsNone(self.claim(102, side="SELL", quantity="0.26"))
        sell = self.claim(102, side="SELL")
        self.store.remember_order_id(sell.client_id, "2")
        with self.assertRaisesRegex(ValueError, "exchange order ID"):
            self.settle(sell.client_id, order_id="3")
        with self.assertRaisesRegex(ValueError, "exceeds the position"):
            self.settle(sell.client_id, order_id="2", base="0.01")
        self.assertEqual(self.store.pending_order().client_id, sell.client_id)
        self.assertEqual(self.store.snapshot().quantity, Decimal("0.25"))

    def test_claim_rejects_an_order_sized_from_a_position_before_a_concurrent_fill(self):
        state = self.store.set_settings(True, Decimal("8"), 100)
        buy = self.claim()
        self.settle(buy.client_id)
        next_buy = self.store.claim_order(
            side="BUY", candle_close=102, price=Decimal("20"), quantity=Decimal("0.25"),
            expected_revision=state.revision, created_ms=200,
            expected_position=(state.quantity, state.entry_cost, state.realized_pnl),
        )
        self.assertIsNone(next_buy)
        self.assertIsNone(self.store.pending_order())

    def test_daily_halt_blocks_buy_until_new_day(self):
        self.store.set_settings(True, Decimal("8"), 100)
        self.store.start_day("2026-12-12", Decimal("1"))
        self.store.halt_for_day("2026-12-12")
        state = self.store.start_day("2026-12-12", Decimal("2"))
        self.assertTrue(state.daily_halted)
        self.assertEqual(state.day_start_equity, Decimal("1"))
        self.assertIsNone(self.claim())

        state = self.store.start_day("2026-12-13", Decimal("2"))
        self.assertFalse(state.daily_halted)
        self.assertEqual(state.day_start_equity, Decimal("2"))
        self.assertIsNotNone(self.claim())

    def test_daily_buy_limit_counts_partial_fills_once_and_rolls_over_at_wib_midnight(self):
        # 16:59 UTC is 23:59 in Jakarta, so both dates below fall on the same UTC day.
        before_midnight = int(datetime(2026, 12, 12, 16, 59, tzinfo=timezone.utc).timestamp()) * 1000
        state = self.store.set_settings(True, Decimal("8"), before_midnight - 1_000, max_daily_buy_orders=1)

        def claim(created_ms, side="BUY"):
            return self.store.claim_order(
                side=side, candle_close=created_ms - 1, created_ms=created_ms,
                price=Decimal("20"), quantity=Decimal("0.1"), expected_revision=state.revision,
            )

        no_fill = claim(before_midnight)
        self.assertIsNone(claim(before_midnight + 1))  # Pending orders still block.
        self.settle(no_fill.client_id, order_id="1", status="canceled", qty="0", quote="0")
        self.assertEqual(self.store.daily_buy_orders(before_midnight + 1), 0)

        partial = claim(before_midnight + 10)
        self.settle(partial.client_id, order_id="2", status="expired", qty="0.05", quote="1")
        self.settle(partial.client_id, order_id="2", status="expired", qty="0.05", quote="1")
        self.store = LiveStore(self.path)
        self.store.initialize()
        self.assertEqual(self.store.daily_buy_orders(before_midnight + 11), 1)
        self.assertIsNone(claim(before_midnight + 20))

        sell = self.store.claim_order(
            side="SELL", candle_close=before_midnight + 29, created_ms=before_midnight + 30,
            price=Decimal("20"), quantity=Decimal("0.05"), expected_revision=state.revision,
        )
        self.assertIsNotNone(sell)
        self.settle(sell.client_id, order_id="3", qty="0.05", quote="1")
        self.assertEqual(self.store.daily_buy_orders(before_midnight + 31), 1)
        self.assertEqual(self.store.daily_buy_orders(before_midnight + 60_000), 0)
        self.assertIsNotNone(claim(before_midnight + 60_000))

import json
import os
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import test_live_aggressive as base
from bot import profit_evaluation as evaluation, profit_live as live, profit_model as model
from bot.buy_diagnostics import Observations
from bot.config import Settings
from bot.live_store import LiveStore
from bot.profit_observer import candidates, observe, publish


def scan_report(rows, signal=base.SIGNAL):
    return dict(mode="combined", status="running", last_observed_ms=signal+1,
                started_ms=signal-300000, ends_ms=signal+86400000,
                coverage=dict(ticker_ms=signal+1, ready=True), markets=[
                    dict(market=name, signal_ms=signal, kind=1, trigger="SMA 9/21",
                         admitted=admit, status="ready", signal="BUY", horizon_minutes=minutes,
                         trend_up=True, regime="bullish", volatility_ok=True, neighbors=25,
                         wins=16, probability=.64, estimated_net_usdt=.1, median_net_usdt=.1, exit_trained=True)
                    for name, minutes, admit in rows])


class ProfitModelTests(unittest.TestCase):
    def test_future_labels_and_overlapping_windows_cannot_vote(self):
        t = base.SIGNAL
        data = [model.Example(s, market, s+1000, s+301000, "cell", .02)
                for s, market in ((t-900000, "A"), (t-780000, "A"), (t-301000, "B"), (t-300500, "C"))]
        m = model.fit(data, t)
        self.assertEqual((m["count"], m["wins"]), (1,1))
        self.assertIsNone(model.estimate(m, "cell"))

    def test_only_validated_bad_patterns_can_veto(self):
        t = base.SIGNAL
        examples = []
        for i in range(350):
            signal = t-(400-i)*60000
            examples.append(model.Example(signal, str(i%20), signal+1000, signal+901000,
                                          "a" if i<250 else "b", -.02 if i<250 else .01))
        m = model.fit(examples, t)
        self.assertFalse(model.estimate(m,"a")["veto"])
        self.assertFalse(model.validate([(.1,.3,-1)] * 300)["validated"])
        self.assertFalse(model.validate([(.9,.1,-1),(.1,.9,1)] * 100)["validated"])
        m["validated"] = model.validate([(.1,.4,-1),(.9,.5,1)] * 100)["validated"]
        self.assertFalse(model.estimate(m,"a")["veto"])
        m["cells"]["a"]["confirmed"] = True
        self.assertTrue(model.estimate(m,"a")["veto"])
        self.assertFalse(model.estimate(m,"b")["veto"])

    def test_drawdown_tracks_realized_peak_and_zero_loss(self):
        s = model.performance([.125,-.25,.125,-.25])
        self.assertEqual((s["net"],s["drawdown"],s["factor"]),(-.25,.375,.5))
        self.assertIsNone(model.performance([.03])["factor"])

    def test_tick_can_exceed_ceiling_even_with_low_spread(self):
        book = replace(base.BOOK, price_tick=D(".01"), bid=D("1"))
        cost = model.entry_cost(book,D(".004044"),D(".001"))
        self.assertEqual(cost["cost"],200)
        self.assertLess(cost["cost"]-cost["tick"],120)

    def test_ranking_preserves_rejections_missing_and_expired_marks(self):
        rows = [dict(market=n, admitted=n!="B", signal_ms=base.SIGNAL) for n in ("A","B","C")]
        marks = {k:dict(signal=base.SIGNAL,stamp=base.NOW,expires=base.NOW+1000,cost=v,feasible=True,score=None)
                 for k,v in zip("ABC",(118,100,103))}
        frame = dict(observed=base.NOW,quotes={"5m":marks})
        result = live.ranked(dict(mode="combined",markets=rows),frame,base.NOW)
        self.assertEqual([r["market"] for r in result["markets"]],["C","B","A"])
        self.assertFalse(result["markets"][1]["admitted"])
        self.assertEqual(live.order(rows,frame,"5m",base.SIGNAL,base.NOW+1001),rows)
        del marks["C"]
        self.assertEqual(live.order(rows,frame,"5m",base.SIGNAL,base.NOW),rows)

    def test_dahono_matched_impact_excludes_missing_results(self):
        reviews = [(i,"X",1,1,5,'{"gate":"pass"}',r,200) for i,r in enumerate(
            ("approved","veto","timeout","veto"))]
        rows = [dict(signal=i,market="X",state="measured",net=n) for i,n in enumerate((.25,-.5,.125))]
        c = evaluation.comparisons(rows,reviews)
        self.assertEqual((c["veto"]["total"],c["veto"]["count"]), (2,1))
        self.assertEqual(c["filtered"]["net"]-c["local"]["net"],.5)


class MeasurementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        flags = patch.dict(os.environ, PROFIT_DIR=tmp.name,LIVE_PROFIT_LEARNING="on",LIVE_DB_PATH=tmp.name+"/live.db")
        flags.start()
        self.addCleanup(flags.stop)
        self.settings = Settings.from_env()
        self.entry = json.dumps(dict(ask="1", quantity="7.92", order_limit_usdt="8", ask_volume_usdt="20",
                                     fee=str(self.settings.live_fee_rate), slip=str(self.settings.slippage)))
        self.store = LiveStore(Path(tmp.name)/"live.db")
        self.store.initialize()
        self.start = evaluation.initialize(base.NOW-60000,self.settings)
        with patch.object(evaluation, "history", return_value=[]):
            self.models = evaluation.train(base.NOW,self.settings)

    @patch.dict(os.environ, LIVE_MULTI_COMBINED="on")
    def test_scan_comparison_keeps_rejections_for_learning_and_times_each_pick(self):
        report = scan_report([("REJECT", 15, False), ("FIRST", 15, True), ("CHEAP", 30, True)])
        features = {r["market"]: dict(momentum_5_pct=.4, volume_ratio=3.) for r in report["markets"]}
        with (patch("bot.market_radar.read_report", return_value={}),
              patch("bot.combined_scan.read_report", return_value=report),
              patch("bot.profit_observer.candle_features", return_value=features)):
            groups = candidates(base.NOW)
        books = {(name, 1): (base.NOW, replace(base.BOOK, bid=D(bid)))
                 for name, bid in zip(features, ("1", ".999", ".9995"))}
        observe(self.start, self.models, groups, books, self.settings, base.NOW)
        due = base.NOW + 15*model.MINUTE
        with closing(evaluation.connect()) as db, db:
            self.assertEqual(db.execute("SELECT count(*) FROM samples WHERE source='5m'").fetchone()[0], 3)
            for minutes in (15, 30):
                at = base.NOW + minutes*model.MINUTE
                exits = {(name, 1): (at, replace(base.BOOK, ask=D("1.03"), bid=D("1.02") if minutes == 15 else D(".99"),
                                                quote_expires_ms=at+9000)) for name in features}
                evaluation.settle(db, exits, at, self.settings)
        self.assertEqual(evaluation.summary(self.start, due, self.models)["5m"]["paired"]["count"], 0)
        p = evaluation.summary(self.start, at, self.models)["5m"]["paired"]
        self.assertEqual((p["count"], p["different"]), (1, 1))
        self.assertGreater(p["original"]["net"], 0)
        self.assertLess(p["chosen"]["net"], 0)

    def test_legacy_scan_ranks_are_incomparable_but_training_is_preserved(self):
        with closing(evaluation.connect()) as db, db:
            due = base.NOW+15*model.MINUTE
            db.execute("""INSERT INTO samples(source,market,signal,observed,due,measured,entry,cell,state,
                           cost,tick,net,p,prior,original,chosen)
                           VALUES ('5m','X',?,?,?,?,?,'cell','measured',101,0,.1,.9,.5,1,1)""",
                       (base.SIGNAL,base.NOW,due,due,self.entry))
        result = evaluation.summary(self.start, due, self.models)["5m"]
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["paired"]["count"], 0)
        self.assertEqual(result["paired"]["legacy"], 1)

    @patch.dict(os.environ, LIVE_MULTI_COMBINED="on")
    def test_rejected_snapshot_does_not_claim_the_first_admitted_pick(self):
        settings = replace(self.settings, live_max_entry_rise_bps=D("110"))
        report = scan_report([("COST", 15, False), ("OK", 15, False)])
        groups = {"1m": [], "5m": [(m, .4, 3., 120) for m in ("COST", "OK")], "scan": report}
        books = {("COST", 1): (base.NOW, replace(base.BOOK, bid=D(".999"))),
                 ("OK", 1): (base.NOW, base.BOOK)}
        observe(self.start, self.models, groups, books, settings, base.NOW)
        for row in report["markets"]:
            row["admitted"] = True
        observe(self.start, self.models, groups, books, settings, base.NOW+1)
        with closing(evaluation.connect()) as db:
            picks = db.execute("SELECT market,observed FROM samples WHERE source='pick5m'").fetchall()
            self.assertEqual(list(map(tuple, picks)), [("OK", base.NOW+1)])

    def test_exit_lot_change_only_sizes_the_sale(self):
        groups = {"1m": [(base.NAME, .4, 3., 120)], "5m": [(base.NAME, .4, 3., 120)]}
        key = base.NAME, 1
        entry = replace(base.BOOK, quantity_min=D(".01"), quantity_step=D(".01"))
        observe(self.start, self.models, groups, {key: (base.NOW, entry)}, self.settings, base.NOW)
        fee, slip = self.settings.live_fee_rate, self.settings.slippage
        expected = D("7.01") * (D("1.026") * (1-slip) * (1-fee) - (1+slip)/(1-fee))
        with closing(evaluation.connect()) as db, db:
            for minutes in (3, 5, 15):
                due = base.NOW + minutes*model.MINUTE
                exit_book = replace(entry, quantity_step=D(1), bid=D("1.026"), ask=D("1.027"),
                                    quote_expires_ms=due+9000)
                evaluation.settle(db, {key: (due, exit_book)}, due, self.settings)
                row = db.execute("SELECT entry, net FROM samples WHERE due=?", (due,)).fetchone()
                self.assertAlmostEqual(row["net"], float(expected))
                self.assertEqual(json.loads(row["entry"])["quantity"], "7.92")

    def test_invalid_or_unproven_buys_cannot_settle_train_or_count(self):
        groups = {"1m": [(base.NAME, .4, 3., 120)], "5m": []}
        key = base.NAME, 1
        observe(self.start, self.models, groups, {key: (base.NOW, base.BOOK)}, self.settings, base.NOW)
        legacy = dict(ask="1", ask_volume_usdt="20", order_limit_usdt="8")
        valid = dict(legacy, quantity="7.92", fee=str(self.settings.live_fee_rate), slip=str(self.settings.slippage))
        with closing(evaluation.connect()) as db, db:
            for bad in (legacy, dict(valid, quantity="8"), dict(valid, quantity="NaN"),
                        dict(valid, quantity=True), dict(valid, fee="0"), dict(valid, ask_volume_usdt="1")):
                row = dict(source="1m", entry=json.dumps(bad))
                self.assertIsNone(evaluation.close_result(row, base.BOOK, self.settings))
            db.execute("""UPDATE samples SET entry=?,state='measured',net=1,measured=due,p=.8,prior=.1""",
                       (json.dumps(legacy),))
        later = base.NOW + 7*model.MINUTE
        with patch.object(evaluation, "history", return_value=[]):
            models = evaluation.train(later, self.settings)
        report = evaluation.summary(self.start, later, models)
        for source in ("1m", "3m"):
            self.assertEqual(models[source]["count"], 0)
            self.assertEqual(models[source]["test"]["count"], 0)
            self.assertEqual(report[source]["paired"]["count"], 0)
            self.assertIsNone(report[source]["example"])
        self.assertEqual(models["3m"]["exit_training"], 0)
        with closing(evaluation.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM samples WHERE state='measured'").fetchone()[0], 2)

    def test_overlapping_five_minute_returns_cannot_unlock_a_forecast(self):
        with closing(evaluation.connect()) as db, db:
            for i in range(60):
                signal = base.SIGNAL - (61-i)*300_000
                observed = signal + (12001 if i % 2 else 2001)
                for market in range(5):
                    net = .08 if market < 3 and i % 2 == 0 else -.08
                    for source, minutes in (("1m", 5), ("3m", 3)):
                        due = observed + minutes*model.MINUTE
                        measured = due + (0 if i % 2 else 10000 + market)
                        db.execute("""INSERT INTO samples
                            (source,signal,market,kind,observed,due,measured,entry,cell,state,net,p,prior)
                            VALUES (?,?,?,1,?,?,?,?,'cell','measured',?,?,.5)""",
                                   (source, signal, str(market), observed, due, measured,
                                    self.entry, net, .9 if net > 0 else .1))
        with patch.object(evaluation, "history", return_value=[]):
            models = evaluation.train(base.NOW, self.settings)
        long, short = models["1m"], models["3m"]
        self.assertEqual((long["count"], long["test"]["count"], short["exit_training"]), (150, 150, 150))
        self.assertEqual(long["cells"]["cell"]["median"], .01)
        self.assertFalse(long["ready"])
        self.assertFalse(long["validated"])
        self.assertIsNone(model.estimate(long, "cell"))
        self.assertEqual(short["count"], 300)
        self.assertNotIn("exit_net", short["cells"]["cell"])

    def test_diagnostics_and_frozen_forecasts_select_independent_intervals(self):
        diagnostics = Observations(self.store.path.parent / "observations.db")
        with closing(diagnostics.connect()) as db, db, closing(evaluation.connect()) as scores, scores:
            db.execute("INSERT INTO monitor VALUES(1,1,0,0,?,?,0,'[]')",
                       (str(self.settings.live_fee_rate), str(self.settings.slippage)))
            for i, delay in enumerate((2001, 12001, 2001, 12002)):
                signal = base.SIGNAL - (5-i)*900_000
                observed = signal + delay
                due = observed + 900_000
                measured = due + 10000
                net = -.08 if i == 1 else .08
                db.execute("""INSERT INTO observations VALUES(?,1,?,'X',1,?,?,'rejected')""",
                           (i, signal, observed, self.entry))
                db.execute("""INSERT INTO missed_samples VALUES(?,
                    '{"spread_pct":0.1,"momentum_5_pct":1,"volume_ratio":3}',NULL)""", (i,))
                db.execute("""INSERT INTO outcomes(observation,minutes,due,status,observed,bid,net)
                    VALUES (?,15,?,'measured',?,'1',?)""", (i, due, measured, net))
                scores.execute("""INSERT INTO samples(source,market,signal,observed,due,measured,entry,cell,state,net,p,prior)
                    VALUES ('5m','X',?,?,?,?,?,'cell','measured',?,?,.5)""",
                               (signal, observed, due, measured, self.entry, net, .5 if i else None))
        with patch.object(evaluation, "database", return_value=diagnostics.path):
            fitted = evaluation.train(base.NOW, self.settings)["5m"]
        self.assertEqual((fitted["count"], fitted["wins"]), (3, 3))
        self.assertEqual((fitted["test"]["count"], fitted["test"]["wins"]), (2, 1))

    def capture_cohort(self, db, width, signal, now, entries):
        scan = scan_report([(e["market"], e.get("horizon", 15), True) for e in entries], signal)
        marks = {e["market"]: dict(e, signal=signal, stamp=now, expires=now+9000) for e in entries}
        frame = dict(observed=now, fitted=signal, quotes={width: marks})
        with patch.dict(os.environ, LIVE_MULTI_COMBINED="on"):
            evaluation.capture(db, width, signal, now, entries, scan=scan, frame=frame)
        return "pick5m" if width == "5m" else width

    def test_long_horizon_skips_15m_veto_and_forces_cost_order(self):
        entry = dict(kind=1, entry=json.loads(self.entry), key="cell", tick=.1, cap=120, feasible=True)
        entries = [dict(entry, market="HIGH", cost=120., score=dict(net=.04, veto=False)),
                   dict(entry, market="LOW", cost=105., horizon=60, score=dict(net=-.02, veto=True))]
        with closing(evaluation.connect()) as db, db:
            source = self.capture_cohort(db, "5m", base.SIGNAL, base.NOW, entries)
            row = db.execute("SELECT market,due FROM samples WHERE source=? AND chosen=1", (source,)).fetchone()
            self.assertEqual(tuple(row), ("LOW", base.NOW+60*model.MINUTE))

    def test_cost_ranking_preserves_known_veto_when_another_score_is_missing(self):
        entry = dict(kind=1, entry={}, key="cell", tick=.1, cap=120, feasible=True, score=None)
        veto = dict(net=-.02, veto=True)
        with closing(evaluation.connect()) as db, db:
            for width, field in (("1m", "m3"), ("5m", "score")):
                entries = [dict(entry, market="A", cost=101., **{field: veto}),
                           dict(entry, market="B", cost=105.),
                           dict(entry, market="C", cost=110., score=dict(net=.04, veto=False))]
                source = self.capture_cohort(db, width, base.SIGNAL, base.NOW, entries)
                chosen = db.execute("SELECT market FROM samples WHERE source=? AND chosen=1", (source,)).fetchone()
                self.assertEqual(chosen[0], "B")

    def test_both_picks_require_the_same_cost_feasibility_and_veto_checks(self):
        entry = dict(kind=1, entry=json.loads(self.entry), key="cell", tick=.1, cap=120, feasible=True, score=None)
        with closing(evaluation.connect()) as db, db:
            for width, field in (("1m", "m3"), ("5m", "score")):
                entries = [dict(entry, market="TOO_HIGH", cost=121.),
                           dict(entry, market="UNAVAILABLE", cost=90., feasible=False),
                           dict(entry, market="VETO", cost=95., **{field: dict(net=.1, veto=True)}),
                           dict(entry, market="FIRST", cost=120.),
                           dict(entry, market="CHEAP", cost=105.)]
                source = self.capture_cohort(db, width, base.SIGNAL, base.NOW, entries)
                self.capture_cohort(db, width, base.SIGNAL, base.NOW+1, [dict(entry, market="LATE", cost=80.)])
                rows = db.execute("SELECT market,original,chosen FROM samples WHERE source=?", (source,)).fetchall()
                self.assertEqual([r[0] for r in rows if r[1]], ["FIRST"])
                self.assertEqual([r[0] for r in rows if r[2]], ["CHEAP"])
                next_signal = base.SIGNAL + 300000
                self.capture_cohort(db, width, next_signal, next_signal+1, entries[:3])
                self.assertEqual(db.execute("SELECT count(*) FROM samples WHERE source=? AND signal=? "
                                            "AND (original OR chosen)", (source, next_signal)).fetchone()[0], 0)

    def test_matched_returns_wait_for_both_exits_and_exclude_missing_counterparts(self):
        entry = dict(kind=1, entry=json.loads(self.entry), key="cell", tick=.1, cap=120, feasible=True, score=None)
        with closing(evaluation.connect()) as db, db:
            for index in (12, 6, 5, 1, 0):
                signal = base.SIGNAL + index*model.MINUTE
                entries = [dict(entry, market=f"A{index}", cost=118.), dict(entry, market=f"B{index}", cost=105.)]
                evaluation.capture(db, "1m", signal, signal+2001, entries)
                db.execute("""UPDATE samples SET state='measured',measured=due+chosen*1000,net=?
                              WHERE source='1m' AND signal=? AND market!='B12'""",
                           (.1 if index in (0, 6) else 1., signal))
        report = evaluation.summary(self.start, base.NOW+18*model.MINUTE, self.models)
        paired = report["1m"]["paired"]
        self.assertEqual((paired["count"], paired["different"]), (2, 2))
        self.assertEqual((paired["overlap"], paired["unmatched"]), (2, 1))
        self.assertEqual((paired["original"]["net"], paired["chosen"]["net"]), (.1, .1))

    def test_new_bar_is_scored_once_and_only_fresh_depth_settles(self):
        groups = {"1m":[(base.NAME,.4,3.,120)],"5m":[]}
        key = (base.NAME,1)
        for now in (base.NOW,base.NOW+100):
            observe(self.start,self.models,groups,{key:(base.NOW,base.BOOK)},self.settings,now)
        due = base.NOW+300000
        with closing(evaluation.connect()) as db, db:
            self.assertEqual(db.execute("select count(*) from samples where source='1m'").fetchone()[0],1)
            book = replace(base.BOOK,bid=D("1.025"),ask=D("1.026"),quote_expires_ms=due+9000)
            evaluation.settle(db,{key:(due-1,book)},due,self.settings)
            evaluation.settle(db,{key:(due,replace(book,bid_quantity=D(0)))},due+1,self.settings)
            self.assertIsNone(db.execute("select net from samples").fetchone()[0])
            evaluation.settle(db,{key:(due,book)},due+2,self.settings)
            self.assertGreater(db.execute("select net from samples").fetchone()[0],0)
        report = evaluation.summary(self.start,due+2,self.models)
        self.assertEqual(report["1m"]["paired"]["count"],1)
        publish("report.json",report)
        self.assertEqual(live.report(self.store,due+2)["live"]["count"],0)
        self.assertIsNone(live.load(due+2))

    def test_worker_recomputes_on_its_own_book_and_obeys_existing_cap(self):
        with self.store._write() as db:
            db.execute(live.SCHEMA)
        row = dict(market=base.NAME,signal_ms=base.SIGNAL,horizon_minutes=15)
        gate = live.inspect(self.store,None,row,base.PAIR,replace(base.BOOK,price_tick=D(".01"),bid=D(1)),
                            [],None,self.settings,base.NOW,D(6))
        self.assertEqual(gate,"cost")
        self.assertEqual(live.inspect(self.store,None,row,base.PAIR,base.BOOK,[],None,self.settings,
                                      base.NOW,D(6),repeated=True),"pass")

    def test_pre_upgrade_scores_cannot_rank_and_fallback_still_checks_cost(self):
        observe(self.start, self.models, {"1m": [], "5m": []}, {}, self.settings, base.NOW)
        frame = live.load(base.NOW)
        self.assertIsNotNone(frame)
        publish("scores.json", dict(frame, version=1))
        old = live.load(base.NOW)
        self.assertIsNone(old)
        row = dict(market=base.NAME, signal_ms=base.SIGNAL, horizon_minutes=15)
        book = replace(base.BOOK, price_tick=D(".01"), bid=D(1))
        self.assertEqual(live.inspect(self.store, old, row, base.PAIR, book, [], None,
                                      self.settings, base.NOW, D(6), repeated=True), "cost")


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    use = base.LiveAggressiveTests.use
    run_worker = base.LiveAggressiveTests.run_worker

    def setUp(self):
        base.LiveAggressiveTests.setUp(self)
        self.use(patch.dict(os.environ, LIVE_PROFIT_LEARNING="on"))

    async def test_model_veto_precedes_paid_api_and_exchange(self):
        self.use(patch.dict(os.environ,LIVE_DAHONO_MODE="veto"))
        self.use(patch.object(live,"inspect",return_value="model"))
        ask = self.use(patch("bot.dahono.ask"))
        result = await self.run_worker(blocked=True)
        ask.assert_not_awaited()
        self.assertFalse(result["orders"])

    async def test_unchanged_local_path_without_model(self):
        self.use(patch.object(live,"load",return_value=None))
        result = await self.run_worker()
        self.assertEqual(result["market"],base.NAME)

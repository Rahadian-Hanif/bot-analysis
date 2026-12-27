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
from bot.config import Settings
from bot.live_store import LiveStore
from bot.profit_observer import observe, publish


class ProfitModelTests(unittest.TestCase):
    def test_future_labels_and_overlapping_windows_cannot_vote(self):
        t = base.SIGNAL
        data = [(t-900000,"A",t-1,"cell",.02), (t-780000,"A",t-1,"cell",.02),
                (t-600000,"B",t,"cell",.03), (t-999000,"C",t+500,"cell",.04)]
        m = model.fit(data,t,5)
        self.assertEqual((m["count"], m["wins"]), (1,1))
        self.assertIsNone(model.estimate(m, "cell"))

    def test_only_validated_bad_patterns_can_veto(self):
        t = base.SIGNAL
        examples = [(t-(400-i)*60000, str(i%20), t-1, "a" if i<250 else "b", -.02 if i<250 else .01)
                    for i in range(350)]
        m = model.fit(examples,t,15)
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
        self.store = LiveStore(Path(tmp.name)/"live.db")
        self.store.initialize()
        self.start = evaluation.initialize(base.NOW-60000,self.settings)
        with patch.object(evaluation, "history", return_value=[]):
            self.models = evaluation.train(base.NOW,self.settings)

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

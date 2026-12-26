"""Forward-only comparison of multi-horizon entries against the 15m live policy.

The scanner publishes a ranking independently of either paper wallet. No live
database or order submission is used here.
"""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from .forward_paper import ForwardConfig, _INITIAL_CASH, _json, _live_state, _read_configuration, _settings
from .horizon_rules import recovery_ok, safe_size
from .live_entry_cost import estimate_entry_cost
from .live_exchange import MarketSnapshot
from .live_store import SCALPING_DUST_FRACTION, SCALPING_DUST_MAX_USDT, _apply_fill
from .live_worker import FEE_RESERVE, JAKARTA, _size
from .market import Candle
from .multi_hold import Hold, REVIEW_GRACE_MS, current_history, estimated_exit, rising
from .scalping_paper import _expected_close
from .scanner_lifecycle import renewed
from .scanner_strategy import Holding, Portfolio, ZERO, _fresh


_ARMS = ("candidate", "baseline")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS run (
    id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL, observed_ms INTEGER NOT NULL,
    samples INTEGER NOT NULL, candidate TEXT NOT NULL, baseline TEXT NOT NULL,
    markets TEXT NOT NULL, coverage TEXT NOT NULL, missing TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (id INTEGER PRIMARY KEY, event TEXT NOT NULL);
"""


def _pack(data) -> str:
    return json.dumps(data, default=str, allow_nan=False, separators=(",", ":"))


@dataclass(slots=True)
class _Wallet(Portfolio):
    horizon_minutes: int | None = None
    initial_qty: str | None = None
    hold_minutes: int = 15
    recovery: bool = False
    recoveries: int = 0
    resized_buys: int = 0

    def report(self) -> dict:
        return dict(Portfolio.report(self), daily_halted=self.arm.portfolio.daily_halted,
                    horizon_minutes=self.horizon_minutes, hold_minutes=self.hold_minutes,
                    recovery=self.recovery, recoveries=self.recoveries, resized_buys=self.resized_buys)

    def _mark(self, config, now, books) -> Decimal:
        p = self.arm.portfolio
        day = datetime.fromtimestamp(now / 1000, JAKARTA).date().isoformat()
        complete = self.holdings.keys() <= books.keys()
        risk = p.realized
        equity = p.cash
        for market, lot in self.holdings.items():
            value = lot.quantity * books[market].bid if market in books else ZERO
            equity += value * (1 - config.fee_rate)
            risk += value * (1 - FEE_RESERVE) - lot.cost
        if complete:
            peak = max(p.peak, equity)
            p = replace(p, equity=equity, peak=peak, drawdown_pct=max(p.drawdown_pct, 100 * (peak - equity) / peak))
            if day != p.day:
                self.arm.daily_buys = 0
                p = replace(p, day=day, daily_reference=risk, daily_halted=False)
        # Missing dust blocks entry and extensions. Continue protective exits
        # against a conservative mark when the active bid is still available.
        if ((complete or self.open_market in books) and not p.daily_halted
                and risk <= p.daily_reference - config.max_daily_loss):
            self.arm.daily_loss_halts += 1
            p = replace(p, daily_halted=True)
        self.arm.portfolio = p
        return risk

    def _fill(self, config, market, book, quantity, side):
        lot = self.holdings.get(market, Holding())
        p = self.arm.portfolio
        state = replace(_live_state(p, config), quantity=lot.quantity, entry_cost=lot.cost)
        buy = side == "BUY"
        price = book.ask if buy else book.bid
        gross = price * quantity
        fee = (quantity if buy else gross) * config.fee_rate
        remaining, cost, pnl = _apply_fill(state, side, quantity, gross, fee if buy else ZERO, ZERO if buy else fee)
        if remaining:
            self.holdings[market] = Holding(remaining, cost, book.bid)
        else:
            self.holdings.pop(market, None)
        self.arm.portfolio = replace(
            p, cash=p.cash - gross if buy else p.cash + gross - fee, realized=pnl,
            buys=p.buys + int(buy), sells=p.sells + int(not buy), fees=p.fees + gross * config.fee_rate,
            spread_cost=p.spread_cost + quantity * (book.ask - book.bid) / 2,
        )
        return dict(action=side, price=str(price), quantity=str(quantity), fee=str(fee),
                    fee_asset=market.split("/")[0] if buy else "USDT",
                    realized_usdt=None if buy else str(pnl - p.realized))

    def _buy(self, config, now, book, row, candidate, risk):
        p = self.arm.portfolio
        if candidate and ("horizon_minutes" not in row or not isinstance(row.get("order_limit_usdt"), str)):
            return None
        try:
            limit = Decimal(row["order_limit_usdt"]) if candidate else config.order_limit
        except ArithmeticError:
            return None
        if not limit.is_finite() or not 0 < limit <= min(config.order_limit, p.cash, Decimal(8)):
            return None
        size = safe_size(book, limit, config.stop_loss)
        cost = size * book.ask * (1 + FEE_RESERVE)
        projected = risk + size * book.bid * (1 - FEE_RESERVE) - cost
        if (not size or cost > limit or p.daily_halted or projected <= p.daily_reference - config.max_daily_loss
                or not estimate_entry_cost(bid=book.bid, ask=book.ask, fee_rate=config.fee_rate,
                                           slippage=config.slippage, max_rise_bps=config.max_rise_bps).within_limit):
            return None
        self.open_market = row["market"]
        self.horizon_minutes = row["horizon_minutes"] if candidate else 15
        self.resized_buys += int(limit < config.order_limit)
        self.arm.daily_buys += 1
        self.arm.opened_ms = now
        event = self._fill(config, self.open_market, book, size, "BUY")
        self.initial_qty = str(self.holdings[self.open_market].quantity)
        return event

    def _next_minutes(self, plan: Hold, opened: int) -> int | None:
        return plan.next_minutes(opened)

    def _exit(self, config, now, books, history, candidate):
        from .multi_signals import exit_reason

        name, opened = self.open_market, self.arm.opened_ms
        book = books.get(name)
        plan = Hold(self.hold_minutes, config.ends_ms, recovery_enabled=candidate)
        deadline = plan.deadline(opened)
        timeout = f"Batas pegang {self.hold_minutes} menit."
        if not book:
            if not self.arm.pending_exit and (now >= deadline or self.recovery):
                self.arm.pending_exit = timeout if now >= deadline else "Harga saat pemulihan tidak tersedia."
                return dict(action="WAIT", reason=self.arm.pending_exit)
            return None
        lot = self.holdings[name]
        if lot.quantity * book.bid * (1 - FEE_RESERVE) > lot.cost:
            self.arm.peak_bid = max(self.arm.peak_bid or ZERO, book.bid)
        state = SimpleNamespace(market=name, holdings=self.holdings, opened_ms=opened,
                                peak_bid=self.arm.peak_bid, halted=self.arm.portfolio.daily_halted,
                                exit_reason=self.arm.pending_exit)
        settings = _settings(config)
        reason = exit_reason(state, book, settings, now, history, check_time=False)
        net, basis = estimated_exit(lot, book, settings)
        positive = net is not None and net > 0
        complete = self.holdings.keys() <= books.keys()
        if not reason and self.recovery:
            if not complete or not current_history(history, now) or not (positive or recovery_ok(net, basis)):
                reason = "Pemulihan berakhir. Batas rugi atau data tidak memadai."
        elif not reason and self.hold_minutes > 15 and not positive:
            reason = "Laba bersih atau volume jual tidak lagi memadai."
        if not reason and now >= deadline:
            following = self._next_minutes(plan, opened)
            recover = plan.can_recover(net, basis)
            if (following and complete and now - deadline <= REVIEW_GRACE_MS and (positive or recover)
                    and rising(history, now)):
                self.hold_minutes, self.recovery = following, recover
                self.recoveries += int(recover)
                return dict(action="RECOVERY" if recover else "EXTEND", hold_minutes=following,
                            estimated_net_usdt=str(net), reason=f"Tren naik. Evaluasi lagi pada menit {following}.")
            reason = timeout
        if not reason:
            return None
        size = _size(lot.quantity / (1 + FEE_RESERVE), book.bid, book)
        if not size or book.bid_quantity < size:
            if not self.arm.pending_exit:
                self.arm.pending_exit = reason
                return dict(action="WAIT", reason=reason)
            return None
        event = self._fill(config, name, book, size, "SELL")
        remaining = self.holdings.get(name, Holding()).quantity
        if (remaining > Decimal(self.initial_qty) * SCALPING_DUST_FRACTION
                or remaining * book.bid > SCALPING_DUST_MAX_USDT):
            self.arm.pending_exit = reason
            return dict(event, reason=reason, duration_ms=now - opened)
        self.initial_qty = None
        self.open_market = self.arm.opened_ms = self.arm.peak_bid = self.arm.pending_exit = None
        self.hold_minutes, self.horizon_minutes, self.recovery = 15, None, False
        return dict(event, reason=reason, duration_ms=now - opened)

    def _select(self, config, now, rows, coverage):
        # Local import keeps this paper store independent of the scanner loop.
        from .multi_signals import pick

        return pick(dict(mode="paper", status="running", started_ms=config.started_ms, ends_ms=config.ends_ms,
                         coverage=coverage, markets=rows, last_observed_ms=now), now)

    def advance(self, config, now, books, candles, rows, coverage, candidate):
        risk = self._mark(config, now, books)
        events = []
        occupied = self.open_market
        if occupied:
            horizon = self.horizon_minutes
            event = self._exit(config, now, books, candles.get(occupied, []), candidate)
            if event:
                events.append(dict(event, market=occupied, horizon_minutes=horizon))
        close = _expected_close(now, "5m")
        selected = self._select(config, now, rows, coverage)
        for row in rows:
            market = row["market"]
            if (row.get("signal") != "BUY" or row.get("tracking_only") or row.get("signal_ms") != close
                    or close < config.started_ms or not 0 < now - close <= 60_000):
                continue
            first = self.seen.get(market, 0) < close
            if first:
                self.seen[market] = close
                self.arm.buy_signals += 1
            event = dict(market=market, action="SKIP", signal_ms=close, reason=row.get("reason"),
                         forecasts=row.get("forecasts", []),
                         order_limit_usdt=row.get("order_limit_usdt", str(config.order_limit)),
                         horizon_minutes=row.get("horizon_minutes", 15), estimated_net_usdt=row.get("estimated_net_usdt"))
            if row is selected and close > (self.arm.last_signal_ms or 0):
                self.arm.last_signal_ms = close
                if occupied:
                    event["reason"] = "Posisi masih terbuka."
                elif market not in books or self.holdings.keys() - books.keys():
                    event["reason"] = "Harga belum lengkap."
                else:
                    fill = self._buy(config, now, books[market], row, candidate, risk)
                    if fill:
                        event.update(fill)
                    else:
                        event["reason"] = "Risiko, biaya, ukuran atau kedalaman pasar tidak memenuhi syarat."
            elif row.get("admitted"):
                event["reason"] = "Peringkat, periode atau data pasar belum memenuhi syarat."
            if first or event["action"] == "BUY":
                events.append(event)
        self._mark(config, now, books)
        return events


class HorizonPaper:
    _filename = "horizon-paper.db"
    # Wallet implementation and whether it uses depth sizing and recovery.
    _policies = {"candidate": (_Wallet, True), "baseline": (_Wallet, False)}

    def __init__(self, directory: Path):
        self.path = directory / self._filename

    def _connect(self, *, read_only=True):
        target = self.path.resolve().as_uri() + "?mode=ro" if read_only else self.path
        db = sqlite3.connect(target, uri=read_only, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def required(self) -> set[str]:
        if not self.path.is_file():
            return set()
        with closing(self._connect()) as db:
            state = db.execute("SELECT candidate,baseline FROM run").fetchone()
        return {name for arm in _ARMS for name in json.loads(state[arm])["holdings"]} if state else set()

    def observe(
        self, config: ForwardConfig, now: int, books: dict[str, MarketSnapshot], candles: dict[str, list[Candle]],
        rows: list[dict], baseline: list[dict], coverage: dict,
    ) -> int | None:
        if not config.started_ms <= now < config.ends_ms:
            return None
        fresh = {name: b for name, b in books.items() if _fresh(b, now)}
        # Never expose an expired BUY. A paper position or its cash balance,
        # however, cannot mutate an independent market admission.
        markets = [dict(r, admitted=False, reason="Harga belum lengkap.")
                   if r.get("admitted") and r["market"] not in fresh else r
                   for r in rows if not r.get("tracking_only")]
        reference = dict(coverage, ready=sum(r.get("status") == "ready" and not r.get("tracking_only")
                                             for r in baseline))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect(read_only=False)) as db, db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            previous = db.execute("SELECT * FROM run").fetchone()
            if previous and now <= previous["observed_ms"]:
                return None
            saved = _read_configuration(previous["config"]) if previous else None
            start = saved.started_ms if saved else now
            cfg = replace(config, started_ms=start, order_limit=min(config.order_limit, Decimal(8)),
                          max_daily_loss=min(config.max_daily_loss, Decimal(1)),
                          stop_loss=min(config.stop_loss, Decimal("0.03")))
            if saved and previous["config"] != _json(cfg) and _json(renewed(saved, now)) != _json(cfg):
                raise ValueError("The multi-horizon comparison's frozen settings changed")
            wallets, missing, deadlines = {}, [], []
            for arm, feed, stats in (("candidate", markets, coverage), ("baseline", baseline, reference)):
                wallet_type, adaptive = self._policies[arm]
                wallet = wallet_type.decode(previous[arm]) if previous else wallet_type()
                for event in wallet.advance(cfg, now, fresh, candles, feed, stats, adaptive):
                    db.execute("INSERT INTO decisions(event) VALUES(?)", (_pack(dict(event, arm=arm, observed_ms=now)),))
                if wallet.holdings.keys() - fresh.keys():
                    missing.append(arm)
                if wallet.open_market:
                    deadlines.append(Hold(wallet.hold_minutes, cfg.ends_ms).deadline(wallet.arm.opened_ms))
                wallets[arm] = _json(wallet)
            db.execute("""
                INSERT INTO run VALUES(1,?,?,1,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET config=excluded.config,
                observed_ms=excluded.observed_ms, samples=samples+1,
                candidate=excluded.candidate, baseline=excluded.baseline, markets=excluded.markets,
                coverage=excluded.coverage, missing=excluded.missing
            """, (_json(cfg), now, wallets["candidate"], wallets["baseline"], _pack(markets),
                  _pack(coverage), _pack(missing)))
            return min(deadlines, default=None)

    def report(self, now: int) -> dict | None:
        if not self.path.is_file():
            return None
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            state = db.execute("SELECT * FROM run").fetchone()
            if not state:
                return None
            events = [json.loads(r[0]) for r in db.execute("SELECT event FROM decisions ORDER BY id DESC LIMIT 48")]
        cfg = _read_configuration(state["config"])
        coverage, missing = json.loads(state["coverage"]), json.loads(state["missing"])
        stale = not 0 <= min(cfg.ends_ms, now) - state["observed_ms"] <= 25_000
        finished = now >= cfg.ends_ms
        partial = missing or coverage.get("reason") or not coverage.get("ready") or (
            min(coverage.get("horizon_ready", 0), coverage.get("ready", 0)) < coverage.get("shortlisted", 0)
        )
        status = "finished" if finished else "stale" if stale else "partial" if partial else "running"
        arms = {}
        for name in _ARMS:
            wallet_type, _ = self._policies[name]
            arm = wallet_type.decode(state[name]).report()
            if stale or name in missing:
                arm.update(equity_usdt=None, net_usdt=None)
            arms[name] = arm
        delta = None
        if not stale and not missing and not (finished and any(a["open_market"] for a in arms.values())):
            delta = str(Decimal(arms["candidate"]["net_usdt"]) - Decimal(arms["baseline"]["net_usdt"]))
        return dict(mode="paper", status=status, started_ms=cfg.started_ms, ends_ms=cfg.ends_ms,
                    last_observed_ms=state["observed_ms"], quote_samples=state["samples"],
                    initial_cash_usdt=str(_INITIAL_CASH), order_limit_usdt=str(cfg.order_limit),
                    max_daily_loss_usdt=str(cfg.max_daily_loss), fee_bps=str(cfg.fee_rate * 10_000),
                    slippage_bps=str(cfg.slippage * 10_000), coverage=coverage, markets=json.loads(state["markets"]),
                    arms=arms, decisions=events, delta_net_usdt=delta)

"""Two independent paper wallets, valued on the same observations in a new period."""

import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from .adaptive_paper import trial_config
from .adaptive_strategy import HOLD_MS
from .forward_paper import ForwardConfig, _INITIAL_CASH, _MAX_SIGNAL_AGE_MS, _json, _read_configuration
from .live_exchange import MarketSnapshot
from .live_store import SCALPING_PILOT_MAX_DAILY_BUYS
from .scalping_paper import _expected_close
from .scalping_store import QUOTE_INTERVAL_SECONDS
from .scanner_feed import MARKETS
from .scanner_lifecycle import renewed
from .scanner_strategy import Portfolio, _depth_block, _fresh


_ARMS = ("full", "eight")
_STALE_MS = 3 * QUOTE_INTERVAL_SECONDS * 1000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS trial (
    id INTEGER PRIMARY KEY CHECK(id=1),
    config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS progress (
    id INTEGER PRIMARY KEY CHECK(id=1),
    observed_ms INTEGER NOT NULL,
    samples INTEGER NOT NULL,
    paired_samples INTEGER NOT NULL,
    complete_samples INTEGER NOT NULL,
    full TEXT NOT NULL,
    eight TEXT NOT NULL,
    coverage TEXT NOT NULL,
    markets TEXT NOT NULL,
    missing_marks TEXT NOT NULL,
    paired INTEGER NOT NULL,
    complete INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (id INTEGER PRIMARY KEY, event TEXT NOT NULL);
"""


def _pack(data) -> str:
    return json.dumps(data, default=str, allow_nan=False, separators=(",", ":"))


def _step(
    wallet: Portfolio, config: ForwardConfig, now: int, books: dict[str, MarketSnapshot],
    rows: list[dict], blocked: str | None,
) -> tuple[list[dict], int, bool]:
    # A token may drop out of the shortlist while we still own it. Keep its bid
    # available for exits and valuation without authorizing another entry.
    active = {row["market"] for row in rows}
    for name in wallet.holdings.keys() - active:
        rows.append(dict(market=name, tracking_only=True, signal="HOLD", admitted=False))
    quotes = {row["market"]: books[row["market"]] for row in rows if row["market"] in books}
    ready = 0
    for row in rows:
        book = quotes.get(row["market"])
        if book is None:
            row.update(signal=None, signal_ms=None, admitted=False, status="no_quote",
                       reason="Menunggu bid dan ask terbaru.")
            continue
        tracked = row.get("tracking_only")
        available = row.get("status") == "ready" and not tracked
        ready += int(available)
        if row.get("signal") != "BUY":
            continue
        stamp = row.get("signal_ms")
        if (blocked or not available or stamp != _expected_close(now, "5m")
                or stamp < config.started_ms or now - stamp > _MAX_SIGNAL_AGE_MS):
            row.update(signal="HOLD", signal_ms=None, admitted=False,
                       reason=blocked or "Menunggu sinyal baru dari pasar yang siap.")
        elif row["admitted"]:
            reason = _depth_block(book, config)
            if reason:
                row.update(admitted=False, reason=reason)
    if wallet.open_market is None and wallet.holdings.keys() - quotes.keys():
        # A partial mark must not set the new WIB day's risk reference or drawdown.
        # Consume each blocked signal once, but leave active positions on the exit path below.
        events = []
        for row in rows:
            if row.get("signal") != "BUY":
                continue
            name, stamp = row["market"], row["signal_ms"]
            if row["admitted"]:
                row.update(admitted=False, reason="Menunggu harga sisa aset.")
            if stamp <= wallet.seen.get(name, 0):
                continue
            wallet.seen[name] = stamp
            wallet.arm.buy_signals += 1
            events.append(dict(
                action="SKIP", market=name, observed_ms=now, signal_ms=stamp, reason=row["reason"],
                probability=row.get("probability"), estimated_net_usdt=row.get("estimated_net_usdt"),
                assessment=row,
            ))
        return events, ready, True
    events = wallet.step(config, quotes, rows, now) if quotes else []
    return events, ready, bool(wallet.holdings.keys() - quotes.keys())


class FullScannerStore:
    def __init__(self, directory: Path):
        self.path = directory / "full-scanner.db"

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        target = self.path.resolve().as_uri() + "?mode=ro" if read_only else self.path
        db = sqlite3.connect(target, uri=read_only, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def initialize(self, now: int) -> ForwardConfig:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
            db.execute("INSERT OR IGNORE INTO trial VALUES(1,?)", (_json(trial_config(now)),))
            return self._window(db, now)

    @staticmethod
    def _window(db, now: int, expected: ForwardConfig | None = None) -> ForwardConfig:
        # Both callers hold BEGIN IMMEDIATE. Re-read the stored value so a
        # concurrent restart cannot append the same ten days a second time.
        raw = db.execute("SELECT config FROM trial WHERE id=1").fetchone()[0]
        current = _read_configuration(raw)
        if expected is not None and raw not in (_json(expected), _json(renewed(expected, now))):
            raise ValueError("Frozen full scanner settings changed.")
        updated = renewed(current, now)
        if updated != current:
            db.execute("UPDATE trial SET config=? WHERE id=1", (_json(updated),))
        return updated

    def renew(self, config: ForwardConfig, now: int) -> ForwardConfig:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return self._window(db, now, config)

    def required(self) -> set[str]:
        """All holdings, including residuals, need prices even after a change of rank."""
        if not self.path.is_file():
            return set()
        with closing(self._connect(read_only=True)) as db:
            previous = db.execute("SELECT full,eight FROM progress").fetchone()
        if not previous:
            return set()
        required = set()
        for name in _ARMS:
            wallet = Portfolio.decode(previous[name])
            required.update(wallet.holdings)
            if wallet.open_market:
                required.add(wallet.open_market)
        return required

    def observe(
        self, config: ForwardConfig, now: int, books: dict[str, MarketSnapshot],
        full_rows: list[dict], eight_rows: list[dict], coverage: dict,
    ) -> int | None:
        if not config.started_ms <= now < config.ends_ms:
            return None
        rows = {"full": [row.copy() for row in full_rows], "eight": [row.copy() for row in eight_rows]}
        if any(len(feed) != len({r["market"] for r in feed}) for feed in rows.values()):
            raise ValueError("Each scanner requires unique market rows.")
        if any(r["market"] not in MARKETS for r in eight_rows):
            raise ValueError("Unexpected market in the eight-coin control.")
        if sum(not r.get("tracking_only") for r in full_rows) > 20:
            raise ValueError("The shortlist cannot contain more than 20 markets.")
        fresh = {name: b for name, b in books.items() if _fresh(b, now)}
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT config FROM trial").fetchone()[0] != _json(config):
                raise ValueError("Frozen full scanner settings changed.")
            previous = db.execute("SELECT * FROM progress").fetchone()
            if previous and now <= previous["observed_ms"]:
                return None
            wallets, ready, missing, deadlines = {}, {}, [], []
            for name in _ARMS:
                wallet = Portfolio.decode(previous[name]) if previous else Portfolio()
                block = coverage.get("reason") if name == "full" else None
                events, ready[name], unpriced = _step(wallet, config, now, fresh, rows[name], block)
                if unpriced:
                    missing.append(name)
                for event in events:
                    event["arm"] = name
                    db.execute("INSERT INTO decisions(event) VALUES(?)", (_pack(event),))
                if wallet.arm.opened_ms:
                    deadlines.append(wallet.arm.opened_ms + HOLD_MS)
                wallets[name] = _json(wallet)
            markets = [r for r in rows["full"] if not r.get("tracking_only")]
            paired = not missing and not coverage.get("reason") and all(ready.values())
            complete = (paired and ready["eight"] == len(MARKETS)
                        and ready["full"] == coverage.get("shortlisted", len(markets)))
            db.execute(
                """
                INSERT INTO progress VALUES(1,?,1,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET observed_ms=excluded.observed_ms, samples=samples+1,
                    paired_samples=paired_samples+excluded.paired_samples,
                    complete_samples=complete_samples+excluded.complete_samples,
                    full=excluded.full, eight=excluded.eight, coverage=excluded.coverage,
                    markets=excluded.markets, missing_marks=excluded.missing_marks,
                    paired=excluded.paired, complete=excluded.complete
                """,
                (now, paired, complete, wallets["full"], wallets["eight"], _pack(coverage),
                 _pack(markets), _pack(missing), paired, complete),
            )
            return min(deadlines, default=None)

    def report(self, now: int) -> dict | None:
        if not self.path.is_file():
            return None
        with closing(self._connect(read_only=True)) as db:
            db.execute("BEGIN")
            config = _read_configuration(db.execute("SELECT config FROM trial").fetchone()[0])
            state = db.execute("SELECT * FROM progress").fetchone()
            decisions = [json.loads(r[0]) for r in db.execute("SELECT event FROM decisions ORDER BY id DESC LIMIT 48")]
        observed = state["observed_ms"] if state else None
        stale = not observed or not 0 <= min(now, config.ends_ms) - observed <= _STALE_MS
        finished = now >= config.ends_ms
        if finished:
            status = "finished"
        elif now < config.started_ms:
            status = "scheduled"
        elif not state and now - config.started_ms <= _STALE_MS:
            status = "waiting"
        elif stale:
            status = "stale"
        else:
            status = "running" if state["complete"] else "partial"
        markets = json.loads(state["markets"]) if state else []
        if stale or finished:
            for row in markets:
                row.update(admitted=False, signal=None, reason="Periode selesai." if finished else "Harga terlambat.")
        missing = json.loads(state["missing_marks"]) if state else []
        arms = {}
        for name in _ARMS:
            wallet = Portfolio.decode(state[name]) if state else Portfolio()
            arms[name] = wallet.report()
            if stale or name in missing:
                arms[name].update(net_usdt=None, equity_usdt=None)
        delta = None
        if state and state["paired"] and not stale and not (finished and any(a["open_market"] for a in arms.values())):
            delta = str(Decimal(arms["full"]["net_usdt"]) - Decimal(arms["eight"]["net_usdt"]))
        return {
            "mode": "paper", "status": status, "started_ms": config.started_ms, "ends_ms": config.ends_ms,
            "last_observed_ms": observed, "initial_cash_usdt": str(_INITIAL_CASH),
            "order_limit_usdt": str(config.order_limit), "max_daily_loss_usdt": str(config.max_daily_loss),
            "max_daily_buys": SCALPING_PILOT_MAX_DAILY_BUYS, "fee_bps": str(config.fee_rate * 10_000),
            "slippage_bps": str(config.slippage * 10_000), "quote_samples": state["samples"] if state else 0,
            "paired_samples": state["paired_samples"] if state else 0,
            "complete_samples": state["complete_samples"] if state else 0,
            "coverage": json.loads(state["coverage"]) if state else {}, "markets": markets, "decisions": decisions,
            "arms": arms, "delta_net_usdt": delta,
        }

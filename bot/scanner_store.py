"""Persist the scanner trials and their shared frozen training set."""

import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from .adaptive_strategy import HOLD_MS, Arm
from .forward_paper import ForwardConfig, _INITIAL_CASH, _json, _read_configuration
from .live_exchange import MarketSnapshot
from .live_store import SCALPING_PILOT_MAX_DAILY_BUYS
from .scanner_comparison import SCHEMA as COMPARISON_SCHEMA, observe_pair, pair_report, trial_status
from .scanner_feed import MARKETS
from .scanner_strategy import BTC, Portfolio, benchmark


_SCHEMA = """
CREATE TABLE IF NOT EXISTS trial (
    id INTEGER PRIMARY KEY CHECK(id=1),
    config TEXT NOT NULL,
    cutoff_ms INTEGER NOT NULL,
    models TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS progress (
    id INTEGER PRIMARY KEY CHECK(id=1),
    observed_ms INTEGER NOT NULL,
    samples INTEGER NOT NULL,
    complete_samples INTEGER NOT NULL,
    scanner TEXT NOT NULL,
    btc TEXT NOT NULL,
    markets TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (id INTEGER PRIMARY KEY, event TEXT NOT NULL);
"""


def _results(
    previous: sqlite3.Row | None, rows: list[dict], events: list[dict], new_signals: set[str],
) -> list[dict]:
    totals = {}
    if previous:
        totals = {row["market"]: row for row in json.loads(previous["markets"])}
    current = {}
    for row in rows:
        name = row["market"]
        past = totals.get(name, {})
        current[name] = dict(
            row, buy_signals=past.get("buy_signals", 0) + (name in new_signals),
            buys=past.get("buys", 0), sells=past.get("sells", 0), realized_usdt=past.get("realized_usdt", "0"),
        )
    for event in events:
        if event["arm"] != "scanner":
            continue
        result = current[event["market"]]
        if event["action"] == "BUY":
            result["buys"] += 1
        if event["action"] == "SELL":
            result["sells"] += 1
            result["realized_usdt"] = str(Decimal(result["realized_usdt"]) + Decimal(event["realized_usdt"]))
    return list(current.values())


class ScannerStore:
    def __init__(self, directory: Path):
        self.path = directory / "market-scanner.db"

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        target = self.path.resolve().as_uri() + "?mode=ro" if read_only else self.path
        db = sqlite3.connect(target, uri=read_only, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def initialize(self) -> tuple[ForwardConfig, dict] | None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + COMPARISON_SCHEMA)
            row = db.execute("SELECT config, models FROM trial").fetchone()
            if row:
                return _read_configuration(row["config"]), json.loads(row["models"])
        return None

    def freeze(self, config: ForwardConfig, models: dict) -> tuple[ForwardConfig, dict]:
        if set(models) != set(MARKETS):
            raise ValueError("The scanner requires exactly one model per market.")
        cutoff = models[BTC]["cutoff_ms"]
        if not 0 < cutoff <= config.model_generated_ms or any(m["cutoff_ms"] != cutoff for m in models.values()):
            raise ValueError("All model histories must end together before the trial.")
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO trial VALUES (1,?,?,?) ON CONFLICT(id) DO NOTHING",
                (_json(config), cutoff, json.dumps(models, allow_nan=False)),
            )
            saved = db.execute("SELECT config,models FROM trial").fetchone()
            return _read_configuration(saved["config"]), json.loads(saved["models"])

    def observe(
        self, config: ForwardConfig, now: int, books: dict[str, MarketSnapshot], rows: list[dict],
        enhanced: list[dict],
    ) -> int | None:
        if not config.started_ms <= now < config.ends_ms or not books:
            return None
        if any(len(group) != len(MARKETS) or {row["market"] for row in group} != set(MARKETS)
               for group in (rows, enhanced)):
            raise ValueError("Each scan must account for all markets.")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT config FROM trial").fetchone()["config"] != _json(config):
                raise ValueError("Frozen scanner trial settings changed.")
            previous = db.execute("SELECT * FROM progress").fetchone()
            if previous and previous["observed_ms"] >= now:
                return None
            deadline = observe_pair(db, config, now, books, rows, enhanced)
            scanner = Portfolio.decode(previous["scanner"]) if previous else Portfolio()
            btc = Arm.decode(previous["btc"]) if previous else Arm()
            before = scanner.seen.copy()
            events = scanner.step(config, books, rows, now)
            new_signals = {name for name, stamp in scanner.seen.items() if before.get(name) != stamp}
            if BTC in books:
                btc_row = next(r for r in rows if r["market"] == BTC)
                event = benchmark(btc, config, books[BTC], btc_row, now)
                if event:
                    events.append(event)
            db.executemany(
                "INSERT INTO decisions(event) VALUES(?)",
                ((json.dumps(event, allow_nan=False),) for event in events),
            )
            complete = all(row["status"] == "ready" for row in rows)
            db.execute(
                """
                INSERT INTO progress VALUES (1,?,1,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET observed_ms=excluded.observed_ms,
                    samples=samples+1, complete_samples=complete_samples+excluded.complete_samples,
                    scanner=excluded.scanner, btc=excluded.btc, markets=excluded.markets
                """,
                (now, int(complete), _json(scanner), _json(btc),
                 json.dumps(_results(previous, rows, events, new_signals), allow_nan=False)),
            )
            deadlines = [arm.opened_ms + HOLD_MS for arm in (scanner.arm, btc) if arm.opened_ms]
            if deadline is not None:
                deadlines.append(deadline)
            return min(deadlines, default=None)

    def report(self, now: int) -> dict | None:
        if not self.path.is_file():
            return None
        with closing(self._connect(read_only=True)) as db:
            db.execute("BEGIN")
            trial = db.execute("SELECT config, cutoff_ms FROM trial").fetchone()
            if not trial:
                return None
            config = _read_configuration(trial["config"])
            saved = db.execute("SELECT * FROM progress").fetchone()
            surge = pair_report(db, config, now)
            decisions = [json.loads(row[0]) for row in db.execute("SELECT event FROM decisions ORDER BY id DESC LIMIT 48")]
        observed = saved["observed_ms"] if saved else None
        samples = saved["samples"] if saved else 0
        complete = saved["complete_samples"] if saved else 0
        rows = json.loads(saved["markets"]) if saved else []
        wallet = Portfolio.decode(saved["scanner"]) if saved else Portfolio()
        scanner = wallet.report()
        btc = Arm.decode(saved["btc"]).report() if saved else Arm().report()
        btc["open_market"] = BTC if btc["open_position_ms"] is not None else None
        status, stale = trial_status(
            now, config.started_ms, config.ends_ms, observed, complete,
            any(row["status"] != "ready" for row in rows), bool(scanner["open_market"] or btc["open_market"]),
        )
        unavailable = {row["market"] for row in rows if row["status"] == "no_quote"}
        outdated = stale or BTC in unavailable or bool(unavailable.intersection(wallet.holdings))
        if stale or now >= config.ends_ms:
            for row in rows:
                row.update(admitted=False, signal=None, reason="Periode selesai." if now >= config.ends_ms else "Kutipan terlambat.")
        delta = Decimal(scanner["net_usdt"]) - Decimal(btc["net_usdt"])
        return {
            "mode": "paper", "status": status, "started_ms": config.started_ms, "ends_ms": config.ends_ms,
            "last_observed_ms": observed, "quote_samples": samples, "complete_samples": complete,
            "initial_cash_usdt": str(_INITIAL_CASH), "order_limit_usdt": str(config.order_limit),
            "max_daily_loss_usdt": str(config.max_daily_loss), "max_daily_buys": SCALPING_PILOT_MAX_DAILY_BUYS,
            "fee_bps": str(config.fee_rate * 10_000), "cutoff_ms": trial["cutoff_ms"],
            "arms": {"scanner": scanner, "btc": btc}, "decisions": decisions, "markets": rows,
            "delta_net_usdt": None if outdated else str(delta), "surge": surge,
        }

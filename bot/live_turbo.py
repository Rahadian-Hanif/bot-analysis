"""One-minute hints from the USDT radar, confirmed independently by the spot worker."""
import os
from decimal import Decimal
from math import isfinite

from . import live_aggressive, market_radar
from .full_feed import Public, _alternate_minutes
from .live_outcomes import settled
from .training_strategy import BAR_MS

MINUTE = 60_000
MOMENTUM = "Turbo Momentum"
BREAKOUT = "Early Breakout"
REENTRY = "Re-entry"
TRIGGERS = (MOMENTUM, BREAKOUT, REENTRY)
REVIEW_EXIT = "Evaluasi Turbo 3 menit · laba bersih belum positif."
RULES = (
    ("turbo", MOMENTUM, "1 menit ≥0,20%, volume naik ≥2× median 5 menit sebelumnya. "
     "Konfirmasi AI dari 100 candle 5 menit tertutup, impas ≤1,20%, veto SELL."),
    ("early", BREAKOUT, "Turbo yang ditutup di atas harga tertinggi 5 candle 1 menit sebelumnya."),
    ("trail", "Dynamic Trailing Stop", "Khusus Turbo. Jarak 0,10% dari puncak, menjadi 0,05% "
     "saat puncak ≥2% di atas biaya per unit. Evaluasi menit ke-3, keluar maksimal menit ke-5 jika bisa terisi."),
    ("reentry", REENTRY, "Sekali dalam 5 menit setelah SELL bersih positif pada pair yang sama. "
     "Wajib ada candle baru penuh dan verifikasi ulang."),
)


def dashboard(db, directory, now, cooldowns):
    from . import profit_live
    radar = market_radar.read_report(directory, now)
    hints = shortlist(radar, now, cooldowns)
    hints = profit_live.order(hints, profit_live.load(now), "1m", now // MINUTE * MINUTE - 1, now)
    history = settled(db, now)
    turbo = [s for s in history if s["trigger"] in TRIGGERS]

    def stats(rows):
        return dict(count=len(rows), wins=sum(s["net_usdt"] > 0 for s in rows),
                    net=sum(s["net_usdt"] for s in rows),
                    predicted=sum(s["estimate_usdt"] is not None for s in rows))

    return dict(status=radar.get("status"), total=radar.get("total"), ready=radar.get("minute_ready"),
                hints=len(hints), top=[r["market"] for r in hints[:3]], observed_ms=radar.get("observed_ms"),
                overall=stats(history), turbo=stats(turbo))


def enabled():
    return os.getenv("LIVE_TURBO") == "on" and live_aggressive.enabled()


def shortlist(radar, now, cooldowns):
    stamp = radar.get("observed_ms") or 0
    end = now // MINUTE * MINUTE
    if (radar.get("status") != "running" or not end <= stamp <= now or now - stamp > 25_000
            or now + 5 * MINUTE >= radar["ends_ms"]):
        return []
    rows = []
    for row in radar.get("signals", []):
        name = row.get("market")
        change, ratio = row.get("change_1m_pct"), row.get("volume_1m_ratio")
        if (not isinstance(name, str) or not name.endswith("/USDT") or not name[:-5].isalnum()
                or row.get("observed_ms") != stamp or cooldowns.get(name, 0) > now
                or "volume" not in row.get("flags", [])
                or not all(type(x) in (float, int) and isfinite(x) for x in (change, ratio))
                or change < .20 or ratio < 2):
            continue
        rows.append(row)
    return sorted(rows, key=lambda x: (-x["change_1m_pct"], -x["volume_1m_ratio"], x["market"]))


def entry_type(db, name, signal, now):
    # A previous re-entry cannot seed another one during this continuation.
    previous = next((s for s in reversed(settled(db, now)) if s["market"] == name), None)
    if not previous or signal - previous["closed_ms"] > 5 * MINUTE:
        return MOMENTUM
    if (previous["net_usdt"] <= 0 or previous["trigger"] == REENTRY
            or previous["available_ms"] > signal or previous["closed_ms"] > signal + 1 - MINUTE):
        return None
    return REENTRY


def candidate(directory, report, now, cooldowns, ledger, *, frame=None):
    if not enabled() or not report or report.get("mode") != "combined":
        return None
    radar = market_radar.read_report(directory, now)
    signal = now // MINUTE * MINUTE - 1
    five = now // BAR_MS * BAR_MS - 1
    coverage = report.get("coverage") or {}
    stamp = report.get("last_observed_ms") or 0
    if (report.get("status") not in ("running", "partial") or not 0 <= now - stamp <= 25_000
            or not report["started_ms"] <= five < stamp or now + 5 * MINUTE >= report["ends_ms"]
            or not coverage.get("ready") or coverage.get("reason")
            or not five < (coverage.get("ticker_ms") or 0) <= stamp
            or radar.get("started_ms") != report["started_ms"] or radar.get("ends_ms") != report["ends_ms"]):
        return None
    veto = {r["market"] for r in report["markets"] if r.get("signal") == "SELL"}
    from .profit_live import order
    for hint in order(shortlist(radar, now, cooldowns), frame, "1m", signal, now):
        name = hint["market"]
        if name in veto:
            continue
        trigger = ledger.turbo_entry(name, signal, now)
        if trigger:
            return dict(market=name, signal_ms=signal, trigger=trigger, horizon_minutes=5, context_ms=five)
    return None


async def verify_minutes(client, pair, row, *, features=None, check=None):
    end = row["signal_ms"] + 1
    bars = await _alternate_minutes(Public(client, spacing=0), pair, end)
    change, ratio, rising = market_radar._movement(bars, end, MINUTE, 5)
    if not rising or change is None or change < .20 or ratio is None or ratio < 2:
        if check:
            if change is None or ratio is None:
                reason = "Data harga atau volume 1 menit belum lengkap."
            elif change < .20:
                reason = "Kenaikan 1 menit di bawah 0,20%."
            elif ratio < 2:
                reason = "Volume 1 menit di bawah 2× median."
            else:
                reason = "Candle 1 menit tidak mengonfirmasi kenaikan."
            check.reject("Candle 1 menit", reason)
        return None
    if features is not None:
        features.extend((change, ratio))
    if row["trigger"] == REENTRY:
        return REENTRY
    if bars[-1].close > max(b.high for b in bars[:-1]):
        return BREAKOUT
    return MOMENTUM


def protective_exit(state, bid, now, net):
    peak = state.peak_bid
    if peak:
        lot = state.holdings[state.market]
        # Tighten the existing 15 bps trail as the peak rises. Never widen it.
        gain = peak * lot.quantity / lot.cost - 1 if lot.cost > 0 else Decimal(0)
        gap = Decimal(".0005") if gain >= Decimal(".02") else Decimal(".001")
        if bid <= peak * (1 - gap):
            return "Dynamic Trailing Stop · bid turun dari puncak."
    if now >= state.opened_ms + 5 * MINUTE:
        return "Batas pegang Turbo 5 menit."
    if now >= state.opened_ms + 3 * MINUTE and (net is None or net <= 0):
        return REVIEW_EXIT
    return None

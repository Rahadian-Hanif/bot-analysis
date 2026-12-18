"""Realized multi-coin SELL evidence for a one-way reduction of BUY size."""

import os
from collections import defaultdict
from decimal import Decimal
from math import fsum, isfinite
from statistics import fmean

_DAY = 86_400_000
_CAPS = {"high": Decimal(0), "medium": Decimal(6), "low": Decimal(8)}
_PUBLIC = ("market", "signal_ms", "closed_ms", "legacy_time", "trigger", "horizon_minutes",
           "hold_minutes", "estimate_usdt", "wins", "net_usdt", "cost_usdt", "return_pct")


def mode() -> str:
    value = os.getenv("LIVE_MULTI_AI_RISK", "off").strip().lower()
    if value not in ("off", "tiered"):
        raise ValueError("LIVE_MULTI_AI_RISK must be off or tiered")
    return value


def _cap(limit, level, policy):
    if not isinstance(limit, Decimal) or not limit.is_finite() or limit < 0:
        raise ValueError("Invalid BUY limit")
    return format(min(limit, _CAPS[level]) if policy == "tiered" else limit, "f")


def _history(samples, now):
    # The knowledge timestamp for legacy receipts can be much later than
    # the SELL. Never make an old loss recent just because the mark moved.
    return sorted((s for s in samples
                   if 0 < s["closed_ms"] <= s.get("available_ms", s["closed_ms"]) <= now
                   and isfinite(s["return_pct"]) and isfinite(s["net_usdt"])),
                  key=lambda s: s["closed_ms"], reverse=True)


def _weighted_mean(recent, row, now):
    if not recent:
        return None

    def weight(sample):
        # Two-day half-life. Unknown legacy features never earn a match.
        value = 2 ** ((sample["closed_ms"] - now) / (2 * _DAY))
        for key in ("trigger", "horizon_minutes"):
            if row.get(key) and row[key] == sample.get(key):
                value *= 2
        return value

    weights = [weight(s) for s in recent]
    return fsum(s["return_pct"] * w for s, w in zip(recent, weights)) / fsum(weights)


def _support(row):
    wins = row.get("wins")
    if type(wins) is not int or not 18 <= wins <= 25:
        return "Syarat 18 dari 25 pembanding untung untuk risiko rendah belum terpenuhi."
    spread, volatility = row.get("spread_bps"), row.get("volatility_bps")
    if not all(type(v) in (float, int) and isfinite(v) for v in (spread, volatility)):
        return "Data spread atau volatilitas belum lengkap."
    if not 0 <= spread <= 20:
        return "Spread di luar rentang 0–20 bps."
    if not (0 < volatility <= 300 and volatility >= 5 * spread):
        return "Volatilitas harus positif, minimal 5 kali spread dan maksimal 300 bps."
    return None


def _profile(history, now, row=None):
    recent = [s for s in history[:8] if now - s["closed_ms"] < 7 * _DAY]
    mean = _weighted_mean(recent, row or {}, now)
    tail = recent[:4]
    losses = sum(s["net_usdt"] < 0 and now - s["closed_ms"] < _DAY for s in tail)
    if losses >= 3:
        level, reason = "high", f"{losses} dari {len(tail)} posisi terakhir di pair ini rugi dalam 24 jam."
    elif sum(s["net_usdt"] > 0 for s in tail) < 3:
        level, reason = "medium", "Belum ada 3 posisi untung dari 4 terakhir pada pair ini dalam 7 hari."
    elif mean <= 0:
        level, reason = "medium", "Rata-rata hasil bersih tertimbang pair ini belum positif."
    elif row is not None and (block := _support(row)):
        level, reason = "medium", block
    else:
        level, reason = "low", "Minimal 3 dari 4 posisi terakhir untung dan rata-rata tertimbang positif."
    return dict(level=level, reason=reason, neighbors=len(recent), mean_pct=mean,
                losses=sum(s["net_usdt"] < 0 for s in recent))


def assess(samples, row, limit: Decimal, now: int) -> dict:
    """Only score the already-selected pair. This function cannot admit a BUY."""
    market = row["market"]
    history = _history((s for s in samples if s["market"] == market), now)
    profile = _profile(history, now, row)
    policy = mode()
    if policy == "off":
        profile["reason"] = "Penyesuaian risiko nonaktif. Batas BUY tetap."
    return dict(market=market, trigger=row.get("trigger"), observed_ms=now,
                cap_usdt=_cap(limit, profile["level"], policy), **profile)


def summary(samples, limit: Decimal, now: int) -> tuple[dict, list]:
    """All-time totals and per-pair historical tiers before current scanner checks."""
    history = _history(samples, now)
    totals = dict(count=len(history), wins=sum(s["net_usdt"] > 0 for s in history),
                  losses=sum(s["net_usdt"] < 0 for s in history),
                  net_usdt=fsum(s["net_usdt"] for s in history),
                  mean_pct=fmean(s["return_pct"] for s in history) if history else None,
                  latest=[{k: s.get(k) for k in _PUBLIC} for s in history[:6]])
    pairs = defaultdict(list)
    for sample in history:
        pairs[sample["market"]].append(sample)
    policy = mode()
    markets = []
    for market, group in pairs.items():
        tier = _profile(group, now)["level"]
        markets.append(dict(market=market, count=len(group), wins=sum(s["net_usdt"] > 0 for s in group),
                            mean_pct=fmean(s["return_pct"] for s in group), level=tier,
                            cap_usdt=_cap(limit, tier, policy)))
    return totals, markets

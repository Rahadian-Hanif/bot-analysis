"""Time-ordered probability and net return estimates for USDT spot candidates."""

import json
from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal, ROUND_CEILING
from math import isfinite, sqrt
from statistics import median
from typing import NamedTuple

from .live_entry_cost import estimate_entry_cost
from .live_worker import FEE_RESERVE


MINUTE = 60_000
WINDOW = 7 * 86400_000
MIN_TRAIN = 300
MIN_TEST = 200


def buy_terms(entry):
    """Read the frozen BUY. Only a subsequent SELL can use the exit lot rules."""
    values = [entry[k] for k in ("ask", "quantity", "order_limit_usdt")]
    if any(not isinstance(v, str) or len(v) > 72 for v in values):
        raise ValueError("Invalid BUY amounts")
    ask, qty, budget = map(Decimal, values)
    depth = Decimal(str(entry["ask_volume_usdt"]))
    if not all(v.is_finite() and isfinite(float(v)) and v > 0 for v in (ask, qty, budget, depth)):
        raise ValueError("Invalid BUY amounts")
    notional = qty * ask
    if not 0 < notional <= depth or not notional * (1 + FEE_RESERVE) <= budget <= 8:
        raise ValueError("Invalid BUY quantity or depth")
    return ask, qty, budget


def valid_entry(raw, fee, slip):
    """Only fixed 8 USDT scanner observations with the active cost basis may vote."""
    try:
        entry = json.loads(raw)
        _, _, budget = buy_terms(entry)
        return (budget == 8 and 0 <= fee < 1 and 0 <= slip < 1
                and all(isinstance(entry[k], str) and Decimal(entry[k]) == value
                        for k, value in (("fee", fee), ("slip", slip))))
    except (KeyError, ArithmeticError, TypeError, ValueError, RecursionError):
        return False


def entry_cost(book, fee, slip):
    """Compare actual price ticks, not the theoretical continuous break-even price."""
    cost = estimate_entry_cost(bid=book.bid, ask=book.ask, fee_rate=fee, slippage=slip,
                               max_rise_bps=Decimal(120))
    if not book.price_tick.is_finite() or book.price_tick <= 0:
        raise ValueError("Invalid price tick")
    steps = ((cost.break_even_bid - book.price_min) / book.price_tick).to_integral_value(rounding=ROUND_CEILING)
    price = book.price_min + steps * book.price_tick
    rounded = (price / book.bid - 1) * 10000
    return dict(spread=float(cost.spread_bps), cost=float(rounded),
                tick=float(rounded - cost.required_rise_bps), feasible=not book.price_max or price <= book.price_max)


def bucket(change, volume, spread):
    if (not all(type(v) in (int, float) and isfinite(v) for v in (change, volume, spread))
            or volume < 0 or spread < 0 or change <= -100):
        raise ValueError("Incomplete features")
    return f"{bisect_right((.2, .6, 1.5), change)}.{bisect_right((2, 5), volume)}.{bisect_right((5, 15), spread)}"


class Example(NamedTuple):
    signal: int
    market: str
    observed: int
    measured: int
    cell: str
    net_per_usdt: float
    p: float | None = None
    prior: float | None = None


def non_overlapping(examples, cutoff):
    """An entry must follow the previous accepted exit on its market."""
    last = {}
    for row in sorted(examples, key=lambda r: r.observed):
        if (not cutoff - WINDOW <= row.signal < row.observed < row.measured < cutoff
                or row.observed <= last.get(row.market, -WINDOW)
                or not isfinite(row.net_per_usdt) or row.net_per_usdt < -1 or not row.cell):
            continue
        last[row.market] = row.measured
        yield row


def fit(examples, cutoff):
    """Use observations whose entry features and bid outcome were already available.

    Collapse overlapping returns on a market. Pool sparse cells toward the population.
    The quote spread is in bps, momentum is a percentage and returns are per USDT.
    """
    groups = defaultdict(list)
    samples = []
    for row in non_overlapping(examples, cutoff):
        # Do not let one exceptional price jump determine a cell's expected profit.
        item = (row.signal, row.market, min(.10, row.net_per_usdt))
        samples.append(item)
        groups[row.cell].append(item)
    count = len(samples)
    wins = sum(x[2] > 0 for x in samples)
    prior = (wins + 1) / (count + 2)
    mean = sum(x[2] for x in samples) / max(1, count)
    cells = {}
    for key, rows in groups.items():
        n = len(rows)
        avg = sum(x[2] for x in rows) / n
        variance = sum((x[2] - avg) ** 2 for x in rows) / max(n - 1, 1)
        positive = sum(x[2] > 0 for x in rows)
        cells[key] = dict(n=n, p=(positive + 30 * prior) / (n + 30),
                          net=(n * avg + 30 * mean) / (n + 30),
                          median=median(x[2] for x in rows),
                          weak=n >= 60 and len({x[1] for x in rows}) >= 10
                          and len({x[0] for x in rows}) >= 30
                          and avg + 2 * sqrt(variance / n) < -.001 and positive / n < .10)
    return dict(count=count, wins=wins, prior=prior, cells=cells, cutoff=cutoff,
                ready=count >= MIN_TRAIN and wins >= 10, validated=False)


def estimate(model, key):
    cell = model["cells"].get(key)
    if not model["ready"] or not cell or cell["n"] < 15:
        return None
    return dict(n=cell["n"], p=cell["p"], net=cell["net"], prior=model["prior"],
                veto=bool(model["validated"] and cell["weak"] and cell.get("confirmed")))


def validate(pairs):
    """Brier error on unseen, timestamped probability forecasts and their frozen base rate."""
    count = len(pairs)
    wins = sum(y > 0 for _, _, y in pairs)
    error = sum((p - (y > 0)) ** 2 for p, _, y in pairs) / count if count else None
    base = sum((prior - (y > 0)) ** 2 for _, prior, y in pairs) / count if count else None
    return dict(count=count, wins=wins, error=error, base=base,
                validated=count >= MIN_TEST and wins >= 10 and error < base)


def performance(values):
    """Each value is one completed position, in chronological close order."""
    peak = equity = drawdown = gains = losses = 0.
    for value in values:
        equity += value
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        gains += max(value, 0)
        losses += max(-value, 0)
    return dict(count=len(values), wins=sum(x > 0 for x in values), net=equity,
                drawdown=drawdown, factor=gains / losses if losses else None)

"""Count independent data gaps and actual coverage while a BUY is still timely."""

from .scalping_paper import _expected_close
from .scanner_strategy import _fresh
from .training_strategy import BAR_MS


class Readiness:
    def __init__(self):
        self.window = dict(window_ms=None, window_ready=0, window_complete=0,
                           window_total=0, window_samples=0)

    def measure(self, feed, names, rows, estimators, extra, books, candles, now):
        close = _expected_close(now, "5m")
        end = close + 1
        selected = set(names)
        quotes = {n for n in selected if n in books and _fresh(books[n], now)}
        history = {n for n in selected if n in candles and len(candles[n]) == 100
                   and candles[n][0].open_time == end - 100 * BAR_MS and candles[n][-1].close_time == close}
        base = selected.intersection(estimators)
        longer = {n for n in selected if set(extra.get(n, {})) == {30, 60, 120}}
        ready = {r["market"] for r in rows if r["status"] == "ready"} & quotes & history & base
        complete = len(ready & longer)
        if 0 < now - close <= 60_000:
            window = self.window
            if window["window_ms"] != end:
                window.update(window_ms=end, window_ready=0, window_complete=0, window_total=0, window_samples=0)
            window["window_samples"] += 1
            # One real snapshot, never the union of pairs seen on different ticks.
            if (len(ready), complete, len(selected)) >= (
                window["window_ready"], window["window_complete"], window["window_total"]
            ):
                window.update(window_ready=len(ready), window_complete=complete, window_total=len(selected))
        return dict(
            total=len(selected), candles=len(history), quotes=len(quotes), models=len(base), complete=complete,
            missing_candles=len(selected - history), missing_quotes=len(selected - quotes),
            missing_models=len(selected - base), missing_horizons=len(selected - longer),
            preparing=len(feed.standby), cached=feed.cached, cache_ok=feed.cache_ok, **self.window,
        )

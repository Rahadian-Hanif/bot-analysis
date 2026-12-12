(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("forward-paper");
  const field = (name) => document.getElementById(`forward-${name}`);
  const refresh = field("refresh");
  const count = new Intl.NumberFormat("id-ID");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const feeAmount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8 });
  const probability = new Intl.NumberFormat("id-ID", { style: "percent", maximumFractionDigits: 2 });
  const timeOptions = {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  };
  const time = new Intl.DateTimeFormat("id-ID", timeOptions);
  const detailedTime = new Intl.DateTimeFormat("id-ID", { ...timeOptions, second: "2-digit" });
  const relativeTime = new Intl.RelativeTimeFormat("id-ID");
  const stateLabels = {
    waiting: "Menunggu kutipan pertama untuk uji paper.",
    running: "Uji paper sedang berjalan.",
    ended: "Periode uji paper selesai.",
  };
  const healthLabels = {
    waiting: ["Menunggu data", "waiting"],
    healthy: ["Normal", "ready"],
    stale: ["Data terlambat", "offline"],
    ended: ["Periode selesai", ""],
  };
  const componentLabels = { worker: "heartbeat worker", candles: "candle 15 menit", quotes: "bid/ask" };
  const weekLabels = { partial: "Periode parsial", running: "Minggu berjalan", complete: "Selesai" };
  let request;
  let timer;

  function number(value, formatter, suffix = "") {
    if (value === null || value === undefined || value === "") return "—";
    const parsed = Number(value);
    return Number.isFinite(parsed) ? `${formatter.format(parsed)}${suffix}` : "—";
  }

  function date(timestamp, formatter = time) {
    return Number.isFinite(timestamp) ? formatter.format(timestamp) : "—";
  }

  function age(timestamp) {
    if (!Number.isFinite(timestamp)) return "";
    const seconds = Math.max(0, Math.floor((Date.now() - timestamp) / 1000));
    if (seconds < 60) return relativeTime.format(-seconds, "second");
    if (seconds < 3600) return relativeTime.format(-Math.floor(seconds / 60), "minute");
    if (seconds < 86400) return relativeTime.format(-Math.floor(seconds / 3600), "hour");
    return relativeTime.format(-Math.floor(seconds / 86400), "day");
  }

  function health(report) {
    const data = report.health;
    const [label, color] = healthLabels[data?.status] ?? ["Menunggu data", "waiting"];
    const badge = field("health-status");
    if (badge.textContent !== label) badge.textContent = label;
    badge.dataset.state = color;
    const detail = field("health-detail");
    const stale = (data?.stale_components ?? []).map((component) => componentLabels[component]).filter(Boolean);
    const description = data?.status === "stale" ? stale.join(", ") : "";
    if (detail.textContent !== description) detail.textContent = description;
    detail.hidden = !description;
    field("heartbeat").textContent = date(data?.heartbeat_ms, detailedTime);
    field("last-candle").textContent = date(data?.last_candle_ms, detailedTime);
    const quoteTime = data?.quote_ms ?? report.last_observed_ms;
    field("latest").textContent = date(quoteTime, detailedTime);
    const quoteAge = field("quote-age");
    quoteAge.textContent = age(quoteTime);
    quoteAge.hidden = !quoteAge.textContent;
    field("unscored-buys").textContent = number(report.unscored_buys, count);
  }

  function status(text, state = "") {
    const node = field("status");
    node.textContent = text;
    node.dataset.state = state;
    node.hidden = !text;
  }

  function metrics(arm, result) {
    field(`${arm}-net`).textContent = number(result?.net_usdt, signed, " USDT");
    field(`${arm}-drawdown`).textContent = number(result?.drawdown_pct, amount, "%");
    field(`${arm}-trades`).textContent = number(result?.completed_trades, count);
    field(`${arm}-average`).textContent = number(result?.avg_realized_usdt, signed, " USDT");
    field(`${arm}-fees`).textContent = number(result?.fees_usdt, amount, " USDT");
    field(`${arm}-spread`).textContent = number(result?.spread_cost_usdt, amount, " USDT");
  }

  function note(cell, value) {
    const detail = document.createElement("small");
    detail.className = "execution";
    detail.textContent = value;
    cell.append(detail);
  }

  function outageDuration(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return "—";
    const minutes = Math.floor(seconds / 60);
    const hours = Math.floor(minutes / 60);
    if (hours > 0) return `${number(hours, count, " jam")} ${number(minutes % 60, count, " menit")}`;
    if (minutes > 0) return `${number(minutes, count, " menit")} ${number(seconds % 60, count, " detik")}`;
    return number(seconds, count, " detik");
  }

  function weeklyStrategy(row, result) {
    const cell = row.insertCell();
    cell.className = "number";
    cell.textContent = number(result?.net_usdt, signed, " USDT");
    note(cell, `Drawdown ${number(result?.drawdown_pct, amount, "%")}`);
    note(cell, `Transaksi selesai ${number(result?.closed_trades, count)}`);
  }

  function weeklySummary(weekly) {
    const weeks = weekly?.weeks ?? [];
    const start = field("weekly-start");
    start.hidden = !Number.isFinite(weekly?.tracked_since_ms);
    start.textContent = start.hidden ? "" : `Pencatatan mingguan sejak ${date(weekly.tracked_since_ms)} WIB.`;
    const rows = weeks.map((week) => {
      const row = document.createElement("tr");
      const period = document.createElement("th");
      period.scope = "row";
      period.textContent = `${date(week.starts_ms)} – ${date(week.ends_ms)}`;
      if (weekLabels[week.status]) note(period, weekLabels[week.status]);
      row.append(period);
      weeklyStrategy(row, week.arms?.baseline);
      weeklyStrategy(row, week.arms?.candidate);

      const outcomes = row.insertCell();
      if (week.outcomes) {
        const { avoided_losses, missed_gains, breakeven, unresolved } = week.outcomes;
        outcomes.textContent = `${number(avoided_losses, count)} rugi · ${number(missed_gains, count)} untung`;
        note(outcomes, `${number(breakeven, count)} impas · ${number(unresolved, count)} menunggu hasil`);
      } else {
        outcomes.textContent = "—";
      }

      const coverage = row.insertCell();
      coverage.textContent = `${number(week.buy_signals, count)} sinyal BUY`;
      note(coverage, `${number(week.unscored_buys, count)} tanpa skor`);
      note(coverage, `${number(week.quote_samples, count)} kutipan pasar`);
      note(coverage, `Gangguan teramati ${outageDuration(week.outage_seconds)}`);
      return row;
    });
    field("weekly-empty").hidden = rows.length > 0;
    field("weekly-table").hidden = rows.length === 0;
    field("weekly-rows").replaceChildren(...rows);
  }

  function decisionCell(row, decision) {
    const cell = row.insertCell();
    cell.className = "reason-cell";
    cell.textContent = decision?.reason || "—";
    let detail;
    if (decision?.code === "cost_limit" && decision.entry_rise_bps != null && decision.max_entry_rise_bps != null) {
      detail = `Impas ${number(decision.entry_rise_bps, amount, " bps")} · Batas ${number(decision.max_entry_rise_bps, amount, " bps")}`;
    } else if (decision?.code === "insufficient_depth"
      && decision.quantity_available != null && decision.quantity_requested != null) {
      detail = `Tersedia ${number(decision.quantity_available, feeAmount)} dari ${number(decision.quantity_requested, feeAmount, " BTC")}`;
    }
    if (detail) note(cell, detail);
  }

  function buyDecisions(entries, outcomes) {
    const signals = new Map();
    for (const entry of entries) {
      if (!signals.has(entry.signal_ms)) signals.set(entry.signal_ms, {});
      signals.get(entry.signal_ms)[entry.arm] = entry;
    }
    const rows = [...signals.values()].map(({ baseline, candidate }) => {
      const entry = candidate ?? baseline;
      const row = document.createElement("tr");
      row.insertCell().textContent = date(entry.signal_ms);
      const quote = row.insertCell();
      quote.className = "number";
      quote.textContent = entry.bid == null || entry.ask == null ? "—"
        : `${number(entry.bid, amount)} / ${number(entry.ask, amount)}`;
      if (entry.spread_bps != null) {
        const spread = document.createElement("small");
        spread.className = "execution";
        spread.textContent = `Spread ${number(entry.spread_bps, amount, " bps")}`;
        quote.append(spread);
      }
      const score = row.insertCell();
      score.className = "number";
      score.textContent = `${number(entry.score, probability)} / ${number(entry.cutoff, probability)}`;
      decisionCell(row, baseline);
      decisionCell(row, candidate);
      const outcome = row.insertCell();
      outcome.className = "number";
      outcome.textContent = number(baseline?.baseline_outcome_usdt ?? candidate?.baseline_outcome_usdt, signed);
      return row;
    });
    field("buy-empty").hidden = rows.length > 0;
    field("buy-decisions").hidden = rows.length === 0;
    field("buy-rows").replaceChildren(...rows);
    const summary = field("buy-outcomes");
    const { avoided_losses = 0, missed_gains = 0, breakeven = 0, unresolved = 0 } = outcomes ?? {};
    summary.hidden = avoided_losses + missed_gains + breakeven + unresolved === 0;
    summary.textContent = summary.hidden ? "" : [
      "Skor di bawah ambang dan baseline membeli",
      `${number(avoided_losses, count)} rugi`, `${number(missed_gains, count)} untung`,
      `${number(breakeven, count)} impas`, `${number(unresolved, count)} menunggu hasil`,
    ].join(" · ");
  }

  function fills(entries) {
    field("empty").hidden = entries.length > 0;
    field("fills").hidden = entries.length === 0;
    const rows = entries.map((entry) => {
      const row = document.createElement("tr");
      const name = entry.arm === "baseline" ? "SMA 9/21" : "Dengan penyaring";
      const side = entry.side === "BUY" ? "Beli" : "Jual";
      const fee = ["BTC", "USDT"].includes(entry.fee_asset) ? number(entry.fee, feeAmount, ` ${entry.fee_asset}`) : "—";
      for (const [index, value] of [date(entry.observed_ms), name, side, number(entry.bid, amount),
        number(entry.ask, amount), number(entry.price, amount), fee].entries()) {
        const cell = row.insertCell();
        if (index >= 3) cell.className = "number";
        cell.textContent = value;
      }
      return row;
    });
    field("fill-rows").replaceChildren(...rows);
  }

  function render(report) {
    field("report").hidden = !report;
    if (!report) {
      status("Uji paper paralel belum tersedia.");
      return;
    }
    status(stateLabels[report.status] ?? "Status uji paper sementara tidak tersedia.");
    field("period").textContent = `${date(report.started_ms)} – ${date(report.ends_ms)}`;
    field("limit").textContent = number(report.order_limit_usdt, amount, " USDT");
    health(report);
    field("quote").textContent = report.last_bid == null || report.last_ask == null
      ? "—" : `${number(report.last_bid, amount)} / ${number(report.last_ask, amount, " USDT")}`;
    field("samples").textContent = `${number(report.signals, count)} sinyal · ${number(report.quote_samples, count)} kutipan`;
    metrics("baseline", report.arms?.baseline);
    metrics("candidate", report.arms?.candidate);
    weeklySummary(report.weekly);
    buyDecisions(report.recent_buy_decisions ?? [], report.filtered_outcomes);
    fills(report.recent_fills ?? []);
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  async function load() {
    window.clearTimeout(timer);
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    refresh.disabled = true;
    section.setAttribute("aria-busy", "true");
    try {
      const response = await fetch("/api/research/buy-filter/forward", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Forward paper report ${response.status}`);
      const payload = await response.json();
      if (!controller.signal.aborted) render(payload.report);
    } catch {
      if (!controller.signal.aborted) status("Uji paper sementara tidak dapat dimuat. Coba segarkan.", "error");
    } finally {
      request = null;
      refresh.disabled = false;
      section.setAttribute("aria-busy", "false");
      if (active()) timer = window.setTimeout(load, controller.signal.aborted ? 0 : 30000);
    }
  }

  function updateVisibility() {
    if (active()) load();
    else {
      window.clearTimeout(timer);
      request?.abort();
    }
  }

  refresh.addEventListener("click", load);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

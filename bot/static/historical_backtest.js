(() => {
  "use strict";

  const byId = (id) => document.getElementById(id);
  const field = (name) => byId(`historical-${name}`);
  const panel = byId("evaluation-view");
  const section = byId("historical-backtest");
  const refresh = field("refresh");
  const countFormat = new Intl.NumberFormat("id-ID");
  const quoteFormat = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signedFormat = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const dateFormat = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
  let request;
  let hasReport = false;

  function status(message, state = "") {
    const node = field("status");
    node.textContent = message;
    node.dataset.state = state;
    node.hidden = !message;
  }

  function date(value) {
    return Number.isFinite(value) ? dateFormat.format(value) : "—";
  }

  function format(value, formatter, suffix = "") {
    if (value === undefined || value === null || value === "") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? `${formatter.format(number)}${suffix}` : "—";
  }

  function periodRange(period) {
    return `${date(Date.parse(period.first_candle_open_utc))} – ${date(Date.parse(period.last_candle_close_utc) + 1)}`;
  }

  function summary(side, strategy, unit, periods) {
    const metrics = strategy.summary;
    field(`${side}-ma`).textContent = `MA ${strategy.fast_ma}/${strategy.slow_ma}`;
    field(`${side}-net`).textContent = format(metrics.net_quote, signedFormat, ` ${unit}`);
    field(`${side}-drawdown`).textContent = format(metrics.max_drawdown_pct, quoteFormat, "%");
    field(`${side}-trades`).textContent = format(metrics.completed_trades, countFormat);
    field(`${side}-profitable`).textContent = `${format(metrics.profitable_periods, countFormat)} dari ${format(periods, countFormat)}`;
  }

  function addDetail(cell, text) {
    const detail = document.createElement("span");
    detail.className = "subtle";
    detail.textContent = text;
    cell.append(detail);
  }

  function renderPeriods(periods, unit) {
    const rows = document.createDocumentFragment();
    for (const period of periods) {
      const row = rows.appendChild(document.createElement("tr"));
      const label = document.createElement("th");
      label.scope = "row";
      label.textContent = periodRange(period);
      addDetail(label, `${format(period.scored_candles, countFormat)} candle`);
      row.append(label);
      for (const side of ["baseline", "candidate"]) {
        const result = period[side];
        const cell = row.insertCell();
        cell.className = "number";
        cell.textContent = format(result.net_quote, signedFormat, ` ${unit}`);
        addDetail(cell, `Drawdown ${format(result.max_drawdown_pct, quoteFormat, "%")} · ${format(result.completed_trades, countFormat)} transaksi selesai`);
      }
    }
    field("periods").replaceChildren(rows);
  }

  function renderCriteria(report) {
    const criteria = [
      ["different_from_baseline", "Parameter MA berbeda dari strategi saat ini"],
      ["positive_net_after_costs", "Laba bersih di atas nol setelah biaya"],
      ["better_net_than_baseline", "Laba bersih melampaui strategi saat ini"],
      ["drawdown_no_worse", "Drawdown setara atau lebih rendah"],
      ["majority_periods", `Unggul dalam minimal ${format(report.thresholds.minimum_win_periods, countFormat)} periode uji`],
      ["minimum_completed_trades", `Minimal ${format(report.thresholds.minimum_completed_trades, countFormat)} transaksi selesai`],
    ];
    const items = document.createDocumentFragment();
    for (const [criterion, label] of criteria) {
      const item = document.createElement("li");
      const verdict = report.criteria[criterion] ? "Tercapai" : "Belum tercapai";
      item.textContent = `${verdict} · ${label}`;
      items.append(item);
    }
    field("criteria-list").replaceChildren(items);
    field("criteria").hidden = false;
  }

  function renderPaper(paper) {
    const states = {
      waiting: "Paper kandidat menunggu candle baru.",
      active: "Paper kandidat aktif.",
      stale: "Paper kandidat menunggu pembaruan candle.",
      unavailable: "Status paper kandidat sementara tidak tersedia.",
    };
    const node = field("paper");
    node.hidden = !paper;
    if (!paper) return;
    const action = paper.latest_action && Number.isFinite(paper.candle_close)
      ? ` Aksi terakhir ${paper.latest_action} pada ${date(paper.candle_close)} WIB.` : "";
    node.textContent = (states[paper.status] ?? states.unavailable) + action;
  }

  function render(payload) {
    const { report, paper_candidate: paper } = payload;
    hasReport = Boolean(report);
    field("report").hidden = !report;
    if (!report) {
      status("Laporan backtest belum tersedia.");
      return;
    }
    const coverage = report.coverage;
    const requested = Number.isFinite(report.requested_days) ? ` · ${format(report.requested_days, countFormat)} hari` : "";
    const gaps = coverage.missing_candles ? ` · ${format(coverage.missing_candles, countFormat)} candle hilang` : "";
    const generated = Number.isFinite(report.generated_ms) ? ` · Diperbarui ${date(report.generated_ms)} WIB` : "";
    field("coverage").textContent = `${report.symbol} · ${report.interval}${requested} · ${format(coverage.received_candles, countFormat)} dari ${format(coverage.expected_candles, countFormat)} candle tersedia · ${format(coverage.contiguous_candles, countFormat)} berurutan${gaps}${generated}`;
    const ready = report.status === "ready";
    field("comparison").hidden = !ready;
    if (!ready) {
      status(`Perbandingan membutuhkan minimal ${format(coverage.required_candles, countFormat)} candle berurutan.`);
      return;
    }

    const [, unit] = report.symbol.split("/");
    const settings = report.settings;
    field("training").textContent = `${periodRange(report.training_period)} · ${format(report.training_period.scored_candles, countFormat)} candle`;
    field("assumptions").textContent = `Modal ${format(settings.starting_quote_per_period, quoteFormat, ` ${unit}`)} per periode · Porsi order ${format(settings.trade_quote, quoteFormat, ` ${unit}`)} · Biaya ${format(Number(settings.fee_bps) / 100, quoteFormat, "%")} · Slippage ${format(Number(settings.slippage_bps) / 100, quoteFormat, "%")}`;
    const verdict = report.candidate_eligible ? "Kandidat layak diuji di paper trading." : "Kandidat belum memenuhi kriteria paper trading.";
    field("verdict").textContent = `${verdict} Kandidat unggul dalam ${format(report.candidate_win_periods, countFormat)} dari ${format(report.periods.length, countFormat)} periode uji.`;
    summary("baseline", report.baseline, unit, report.periods.length);
    summary("candidate", report.candidate, unit, report.periods.length);
    renderPeriods(report.periods, unit);
    renderCriteria(report);
    renderPaper(paper);
    status("");
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  async function load() {
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    refresh.disabled = true;
    section.setAttribute("aria-busy", "true");
    if (!hasReport) status("Memuat backtest historis…");
    try {
      const response = await fetch("/api/evaluation/history", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Historical backtest ${response.status}`);
      const payload = await response.json();
      if (!controller.signal.aborted) render(payload);
    } catch {
      if (!controller.signal.aborted) {
        const message = hasReport ? "Pembaruan gagal. Hasil terakhir masih tampil." : "Laporan backtest sementara tidak tersedia. Coba segarkan.";
        status(message, "error");
      }
    } finally {
      request = null;
      refresh.disabled = false;
      section.setAttribute("aria-busy", "false");
      if (controller.signal.aborted && active()) load();
    }
  }

  function updateVisibility() {
    if (active()) load();
    else request?.abort();
  }

  refresh.addEventListener("click", load);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

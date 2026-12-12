(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("buy-filter-evaluation");
  const field = (name) => document.getElementById(`training-${name}`);
  const refresh = field("refresh");
  const count = new Intl.NumberFormat("id-ID");
  const decimal = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const dates = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
  let request;
  let hasReport = false;

  function number(value, formatter, suffix = "") {
    if (value === undefined || value === null || value === "") return "—";
    const parsed = Number(value);
    return Number.isFinite(parsed) ? `${formatter.format(parsed)}${suffix}` : "—";
  }

  function percent(bps) {
    return bps == null || bps === "" ? "—" : number(Number(bps) / 100, decimal, "%");
  }

  function date(timestamp) {
    return Number.isFinite(timestamp) ? dates.format(timestamp) : "—";
  }

  function status(message, state = "") {
    const node = field("status");
    node.textContent = message;
    node.dataset.state = state;
    node.hidden = !message;
  }

  function summary(side, metrics) {
    field(`${side}-net`).textContent = number(metrics?.net_usdt, signed, " USDT");
    field(`${side}-drawdown`).textContent = number(metrics?.drawdown_pct, decimal, "%");
    field(`${side}-trades`).textContent = number(metrics?.completed_trades, count);
    field(`${side}-blocked`).textContent = number(metrics?.blocked_signals, count);
  }

  function observedFees(fees) {
    const sides = ["BUY", "SELL"].filter((side) => fees?.[side]?.fills > 0);
    const node = field("fees");
    node.hidden = sides.length === 0;
    node.textContent = sides.length ? `Median biaya dari fill live · ${sides.map((side) => {
      const sample = fees[side];
      return `${side} ${percent(sample.median_fee_bps)} dari ${number(sample.fills, count)} fill`;
    }).join(" · ")}.` : "";
  }

  function render({ report, quotes }) {
    const observed = field("quotes");
    observed.hidden = !quotes;
    if (quotes) {
      const latest = Number.isFinite(quotes.latest_observed_ms) ? ` · Terakhir ${date(quotes.latest_observed_ms)} WIB` : "";
      observed.textContent = `${number(quotes.observations, count)} kutipan bid/ask tercatat${latest}.`;
    }
    hasReport = Boolean(report?.status === "ready" && report.test);
    field("report").hidden = !hasReport;
    field("export").hidden = !report?.dataset?.csv;
    if (!hasReport) {
      status("Hasil uji penyaring BUY belum tersedia.");
      return;
    }

    const dataset = report.dataset;
    field("period").textContent = `${date(report.split.test_start_ms)} – ${date(report.split.end_ms)}`;
    field("costs").textContent = `Biaya ${percent(report.fee_bps)} · Slippage ${percent(report.slippage_bps)}`;
    field("dataset").textContent = `${number(dataset.signals, count)} sinyal BUY · ${number(dataset.training_labeled, count)} label training · ${number(dataset.test_labeled, count)} label uji · ${number(dataset.matched_bid_ask, count)} sinyal dengan kutipan bid/ask.`;
    field("verdict").textContent = report.candidate_passes_paper_criteria
      ? "Kandidat memenuhi kriteria uji paper."
      : "Kandidat belum memenuhi kriteria uji paper.";
    observedFees(report.observed_fill_fees);
    summary("baseline", report.test.baseline);
    summary("candidate", report.test.candidate);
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
    if (!hasReport) status("Memuat hasil uji…");
    try {
      const response = await fetch("/api/research/buy-filter", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Buy filter report ${response.status}`);
      const payload = await response.json();
      if (!controller.signal.aborted) render(payload);
    } catch {
      if (!controller.signal.aborted) status("Hasil uji sementara tidak tersedia. Coba segarkan.", "error");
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

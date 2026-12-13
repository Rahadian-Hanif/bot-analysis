(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("meme-paper");
  const field = (name) => document.getElementById(`meme-paper-${name}`);
  const refresh = field("refresh");
  const count = new Intl.NumberFormat("id-ID");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const dateFormat = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
  const stateLabels = {
    waiting: "Menunggu candle tertutup dari periode uji.",
    running: "Uji paper berjalan. Hasil masih sementara.",
    settling: "Periode masuk selesai. Hasil BUY terakhir masih diproses.",
    complete: "Periode uji selesai.",
  };
  let request;
  let timer;
  let complete = false;

  function format(value, formatter, suffix = "") {
    if (value == null || value === "") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? `${formatter.format(number)}${suffix}` : "—";
  }

  function percent(bps, formatter = amount) {
    return bps != null && bps !== "" ? format(Number(bps) / 100, formatter, "%") : "—";
  }

  function date(timestamp) {
    return Number.isFinite(timestamp) ? dateFormat.format(timestamp) : "—";
  }

  function status(message, state = "") {
    const node = field("status");
    node.textContent = message;
    node.dataset.state = state;
    node.hidden = !message;
  }

  function renderMarket(key, market, waiting) {
    field(`${key}-spread`).textContent = percent(market?.spread_bps);
    field(`${key}-breakeven`).textContent = percent(market?.break_even_bps);
    field(`${key}-signals`).textContent = waiting ? "—" : format(market?.buy_signals, count);

    for (const minutes of [15, 45]) {
      const cell = field(`${key}-${minutes}`);
      const horizon = market?.horizons?.find((row) => row.minutes === minutes);
      if (waiting || !horizon?.eligible_signals) {
        cell.textContent = waiting ? "—" : "Belum ada hasil";
        continue;
      }

      const detail = document.createElement("small");
      detail.className = "subtle";
      const settled = format(horizon.eligible_signals, count);
      const breakeven = format(horizon.breakeven_count, count);
      detail.textContent = `${breakeven}/${settled} impas atau untung`;
      const median = `${percent(horizon.median_net_bps, signed)} · ${format(horizon.median_net_usdt, signed, " USDT")} median bersih`;
      cell.replaceChildren(median, detail);
    }
  }

  function render(report) {
    complete = report?.status === "complete";
    field("report").hidden = !report;
    if (!report) {
      status("Laporan uji paper DOGE dan PEPE belum tersedia.");
      return;
    }

    const waiting = report.status === "waiting";
    status(stateLabels[report.status] ?? "Status uji paper belum tersedia.");
    field("period").textContent = `${date(report.start_ms)} – ${date(report.end_ms)}`;
    field("observed").textContent = waiting ? "—" : date(report.observed_until_ms);
    field("budget").textContent = format(report.order_limit_usdt, amount, " USDT");
    field("costs").textContent = `Fee ${percent(report.fee_bps)}/sisi · Slippage ${percent(report.slippage_bps)}/sisi · Spread dari median ${format(report.spread_samples, count)} kutipan awal per pair`;
    renderMarket("doge", report.markets?.find((row) => row.market === "DOGE/USDT"), waiting);
    renderMarket("pepe", report.markets?.find((row) => row.market === "PEPE/USDT"), waiting);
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
    if (field("report").hidden) status("Memuat hasil uji paper DOGE dan PEPE…");
    try {
      const response = await fetch("/api/research/meme-paper", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Meme paper report ${response.status}`);
      const payload = await response.json();
      if (!controller.signal.aborted) render(payload.report);
    } catch {
      if (!controller.signal.aborted) {
        const message = field("report").hidden ? "Laporan sementara tidak tersedia. Coba segarkan."
          : "Pembaruan gagal. Hasil terakhir masih tampil.";
        status(message, "error");
      }
    } finally {
      request = null;
      refresh.disabled = false;
      section.setAttribute("aria-busy", "false");
      if (active() && !complete) timer = window.setTimeout(load, controller.signal.aborted ? 0 : 60000);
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

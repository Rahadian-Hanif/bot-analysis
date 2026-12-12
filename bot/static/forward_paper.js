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
  const time = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
  const stateLabels = {
    waiting: "Menunggu kutipan pertama untuk uji paper.",
    running: "Uji paper sedang berjalan.",
    ended: "Periode uji paper selesai.",
  };
  let request;
  let timer;

  function number(value, formatter, suffix = "") {
    if (value === null || value === undefined || value === "") return "—";
    const parsed = Number(value);
    return Number.isFinite(parsed) ? `${formatter.format(parsed)}${suffix}` : "—";
  }

  function date(timestamp) {
    return Number.isFinite(timestamp) ? time.format(timestamp) : "—";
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
    field("latest").textContent = date(report.last_observed_ms);
    field("quote").textContent = report.last_bid == null || report.last_ask == null
      ? "—" : `${number(report.last_bid, amount)} / ${number(report.last_ask, amount, " USDT")}`;
    const samples = [`${number(report.signals, count)} sinyal`, `${number(report.quote_samples, count)} kutipan`];
    if (report.unscored_buys > 0) samples.push(`${number(report.unscored_buys, count)} sinyal BUY tanpa skor`);
    field("samples").textContent = samples.join(" · ");
    metrics("baseline", report.arms?.baseline);
    metrics("candidate", report.arms?.candidate);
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

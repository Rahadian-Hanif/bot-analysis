(() => {
  "use strict";

  const panel = document.getElementById("live-trading-view");
  const btcReports = document.getElementById("trading-btc-reports");
  const section = document.getElementById("live-insights");
  const field = name => document.getElementById("live-insights-" + name);
  const refresh = field("refresh");
  const status = field("status");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 6 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 6, signDisplay: "exceptZero" });
  const percent = new Intl.NumberFormat("id-ID", { style: "percent", maximumFractionDigits: 4 });
  const dates = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  let request;
  let timer;

  const valid = value => value != null && value !== "" && Number.isFinite(Number(value));
  const fmt = (value, formatter = amount, suffix = "") =>
    valid(value) ? formatter.format(Number(value)) + suffix : "—";
  const date = value => fmt(value, dates);
  const usdt = value => fmt(value, amount, " USDT");
  const rate = bps => valid(bps) ? percent.format(Number(bps) / 10000) : "—";
  const text = (name, value) => { field(name).textContent = value; };

  function pnl(node, value, suffix = "") {
    node.classList.add("pnl-value");
    node.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "flat";
    node.textContent = fmt(value, signed, suffix);
  }

  function historyRow(item) {
    const tr = document.createElement("tr");
    function cell(label, detail) {
      const td = tr.insertCell();
      if (td.cellIndex) td.className = "number";
      td.textContent = label;
      if (detail) {
        const note = document.createElement("small");
        note.textContent = detail;
        td.append(note);
      }
      return td;
    }
    cell(date(item.snapshot_ms), item.status === "partial" ? "Sebagian hari" : "Awal hari");
    cell(fmt(item.opening_usdt));
    cell(fmt(item.current_usdt), date(item.observed_ms));
    pnl(cell(""), item.change_usdt);
    return tr;
  }

  function renderEquity(equity, running) {
    const fresh = running && equity?.fresh;
    const partial = equity?.status === "partial";
    pnl(field("change"), fresh ? equity.change_usdt : null, " USDT");
    text("period", !equity?.snapshot_ms ? "Menunggu acuan hari ini"
      : partial ? "Perubahan · sebagian hari" : "Perubahan sejak awal hari");
    text("opening", fmt(equity?.opening_usdt));
    text("current", fmt(fresh ? equity.current_usdt : null));
    text("reference", date(equity?.snapshot_ms));
    text("equity-note", !fresh
      ? equity?.reason || "Menunggu catatan ekuitas yang valid."
      : "Terakhir " + date(equity.observed_ms) + " WIB");
    const history = equity?.history ?? [];
    field("history").hidden = !history.length;
    field("days").replaceChildren(...history.map(historyRow));
  }

  function renderMarket(market) {
    const regime = market?.regime;
    const labels = { bullish: "Bullish", bearish: "Bearish", sideways: "Sideways" };
    text("direction", labels[regime] ?? "—");
    field("direction").dataset.regime = regime ?? "";
    text("signal", market ? "Sinyal 5 mnt · " + (market.signal ?? "—") : "Menunggu candle terkini");
    field("hour").dataset.pnl = market?.hour_move_bps > 0 ? "gain" : market?.hour_move_bps < 0 ? "loss" : "flat";
    text("hour", rate(market?.hour_move_bps));
    text("volatility", rate(market?.volatility_bps));
    text("trend", market?.trend_up == null ? "—" :
      (market.trend_up ? "Naik" : "Belum naik") + " · " + rate(market.trend_gap_bps));
    text("candle", market ? "Candle ditutup " + date(market.candle_ms) + " WIB" : "");
  }

  function renderOpportunity(o) {
    const enough = o?.neighbors > 0 && valid(o.probability);
    text("probability", fmt(enough ? o.probability : null, percent));
    text("samples", enough ? fmt(o.wins) + " dari " + fmt(o.neighbors) + " untung dalam 15 menit"
      : "Peluang belum tersedia");
    pnl(field("net"), enough ? o.estimated_net_usdt : null, " USDT");
    text("rise", rate(o?.required_rise_bps));
    text("target", usdt(o?.break_even_bid));
    text("outlook", o?.reason || "Menunggu harga dan volume terkini.");
    text("book", o ? "Bid " + usdt(o.bid) + " · Ask " + usdt(o.ask) + " · Spread " + rate(o.spread_bps)
      + " · Harga pada " + date(o.quote_ms) + " WIB" : "");
    text("cost", o ? "Nilai simulasi " + usdt(o.notional_usdt) + " dari batas " + usdt(o.order_limit_usdt)
      + ". Biaya " + rate(o.fee_bps) + " dan slippage " + rate(o.slippage_bps)
      + " per sisi. Batas kenaikan untuk impas " + rate(o.max_rise_bps) + "."
      + (o.cutoff_ms ? " Riwayat hingga " + date(o.cutoff_ms) + " WIB." : "") : "");
  }

  function render(report) {
    const running = report?.status === "running";
    const message = running ? "Pemantauan aktif" : report?.status === "stale"
      ? "Data pemantauan terlambat" : "Menunggu pemantauan";
    status.dataset.state = running ? "ready" : "waiting";
    status.textContent = message + (report?.last_poll_ms ? " · " + date(report.last_poll_ms) + " WIB" : "");
    renderEquity(report?.equity, running);
    renderMarket(running ? report.market : null);
    renderOpportunity(running ? report.opportunity : null);
    field("data").hidden = !report;
  }

  function active() {
    return !panel.hidden && btcReports.open && document.visibilityState !== "hidden";
  }

  async function load() {
    if (!active() || request) return;
    window.clearTimeout(timer);
    const controller = new AbortController();
    request = controller;
    refresh.disabled = true;
    section.setAttribute("aria-busy", "true");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      const response = await fetch("/api/trading/live/insights", { cache: "no-store", signal });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error("HTTP " + response.status);
      const report = await response.json();
      if (!controller.signal.aborted) render(report);
    } catch {
      if (controller.signal.aborted) return;
      field("data").hidden = true;
      status.dataset.state = "offline";
      status.textContent = "Laporan ekuitas dan pasar gagal dimuat. Coba segarkan.";
    } finally {
      if (request === controller) {
        request = null;
        refresh.disabled = false;
        section.setAttribute("aria-busy", "false");
        if (active()) timer = window.setTimeout(load, 15000);
      }
    }
  }

  function updateVisibility() {
    if (active()) return load();
    window.clearTimeout(timer);
    request?.abort();
    request = null;
    refresh.disabled = false;
    section.setAttribute("aria-busy", "false");
    field("data").hidden = true;
  }

  refresh.addEventListener("click", load);
  btcReports.addEventListener("toggle", updateVisibility);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

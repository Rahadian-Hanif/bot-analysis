(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("market-scanner");
  const field = (name) => document.getElementById(`market-scanner-${name}`);
  const views = field("views");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const price = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const time = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", dateStyle: "medium", timeStyle: "short",
  });
  const states = {
    waiting: "Menunggu awal uji", running: "Berjalan", partial: "Data sebagian",
    stale: "Kutipan terlambat", complete: "Selesai", incomplete: "Selesai dengan data parsial",
  };
  const marketStates = {
    no_quote: "Menunggu bid/ask", no_candles: "Menunggu candle", insufficient_samples: "Sampel belum cukup",
  };
  const names = { scanner: "Scanner", btc: "AI Adaptive BTC" };
  const regimes = { bullish: "Naik", bearish: "Turun", sideways: "Mendatar" };
  const columns = {
    signals: ["Koin", "Est. neto (USDT)", "Peluang untung", "Volatilitas", "Penilaian"],
    book: ["Koin", "Bid", "Ask", "Spread", "Kenaikan impas", "Volume bid", "Volume ask"],
    outcomes: ["Koin", "Sinyal BUY", "BUY", "SELL", "Realisasi (USDT)", "Sampel latih"],
  };
  let view = "signals";
  let report;
  let request;
  let timer;

  function format(value, formatter = amount, unit = "") {
    if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
    return formatter.format(Number(value)) + unit;
  }

  function date(ms) {
    return ms == null ? "—" : time.format(ms);
  }

  function percent(bps) {
    return bps == null ? "—" : format(bps / 100, amount, "%");
  }

  function probability(value) {
    return value == null ? "—" : format(value * 100, amount, "%");
  }

  function pnl(node, value, unit = "") {
    node.classList.add("pnl-value");
    node.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "flat";
    node.textContent = format(value, signed, unit);
  }

  function header(text, scope, numeric = false) {
    const node = document.createElement("th");
    node.scope = scope;
    if (numeric) node.className = "number";
    node.textContent = text;
    return node;
  }

  function cell(row, text, style = "number") {
    const node = row.insertCell();
    node.className = style;
    node.textContent = text;
    return node;
  }

  function note(node, text) {
    const detail = document.createElement("small");
    detail.className = "subtle";
    detail.textContent = text;
    node.append(detail);
  }

  function comparison() {
    const { scanner, btc } = report.last_observed_ms ? report.arms ?? {} : {};
    for (const [prefix, arm] of [["", scanner], ["btc-", btc]]) {
      pnl(field(prefix + "net"), arm?.net_usdt, " USDT");
      field(prefix + "orders").textContent = !arm ? "Menunggu data"
        : arm.buys ? `${format(arm.buys)} BUY · ${format(arm.sells)} SELL` : "Belum ada BUY";
    }
    pnl(field("delta"), scanner && btc ? report.delta_net_usdt : null, " USDT");
    const metrics = [
      ["Realisasi (USDT)", "realized_usdt"], ["Biaya (USDT)", "fees_usdt"],
      ["Drawdown maks.", "drawdown_pct"], ["BUY hari ini", "daily_buys"], ["Posisi", "open_market"],
    ];
    if (scanner?.daily_loss_halts || btc?.daily_loss_halts) metrics.push(["Hari kena batas rugi", "daily_loss_halts"]);
    field("comparison").replaceChildren(...metrics.map(([label, key]) => {
      const row = document.createElement("tr");
      row.append(header(label, "row"));
      for (const arm of [btc, scanner]) {
        const column = cell(row, "—");
        if (!arm) continue;
        if (key === "realized_usdt") pnl(column, arm[key]);
        else if (key === "daily_buys") column.textContent = `${format(arm[key])} / ${format(report.max_daily_buys)}`;
        else if (key === "open_market") {
          column.textContent = arm.open_market ?? "Kosong";
          if (arm.pending_exit) note(column, "Menunggu SELL");
        } else column.textContent = format(arm[key], amount, key === "drawdown_pct" ? "%" : "");
      }
      return row;
    }));
  }

  function marketRow(item) {
    const row = document.createElement("tr");
    const coin = header(item.market.split("/")[0], "row");
    row.append(coin);
    if (view === "signals") {
      note(coin, item.signal ?? "—");
      coin.dataset.admitted = String(item.admitted);
      pnl(cell(row, ""), item.estimated_net_usdt);
      cell(row, probability(item.probability));
      const volatility = cell(row, percent(item.volatility_bps));
      note(volatility, regimes[item.regime] ?? "—");
      const explanation = item.reason || marketStates[item.status] || "—";
      const reason = cell(row, explanation, "reason-cell");
      if (item.admitted) note(reason, "Lolos filter BUY");
    } else if (view === "book") {
      cell(row, format(item.bid, price));
      cell(row, format(item.ask, price));
      cell(row, percent(item.spread_bps));
      cell(row, percent(item.required_rise_bps));
      cell(row, format(item.bid_volume_usdt));
      cell(row, format(item.ask_volume_usdt));
    } else {
      cell(row, format(item.buy_signals));
      cell(row, format(item.buys));
      cell(row, format(item.sells));
      pnl(cell(row, ""), item.realized_usdt);
      cell(row, format(item.samples));
    }
    return row;
  }

  function renderMarkets() {
    const markets = report.markets ?? [];
    const notes = {
      signals: "Urutan berdasarkan kelayakan BUY dan estimasi neto 15 menit dari 25 periode serupa saat tren naik. Estimasi di luar sinyal BUY hanya sebagai acuan.",
      book: "Harga dan nilai volume pada bid dan ask terbaik dalam USDT. Kenaikan impas mencakup spread, biaya, dan estimasi slippage.",
      outcomes: `Hasil scanner per koin. Model memakai data sebelum ${date(report.cutoff_ms)} WIB.`,
    };
    field("note").textContent = notes[view];
    field("markets").hidden = !markets.length;
    field("columns").replaceChildren(...columns[view].map((text, index) =>
      header(text, "col", index > 0 && text !== "Penilaian")));
    field("rows").replaceChildren(...markets.map(marketRow));
  }

  function decisionRow(item) {
    const row = document.createElement("tr");
    cell(row, date(item.observed_ms), "");
    cell(row, names[item.arm], "");
    cell(row, item.market, "");
    const action = cell(row, item.action, "");
    if (item.price != null) note(action, format(item.price, price, " USDT"));
    cell(row, item.reason, "reason-cell");
    cell(row, probability(item.probability));
    pnl(cell(row, ""), item.estimated_net_usdt);
    pnl(cell(row, ""), item.realized_usdt);
    return row;
  }

  function render() {
    const status = field("status");
    field("report").hidden = !report;
    field("period").textContent = report ? `${date(report.started_ms)} – ${date(report.ends_ms)} WIB` : "";
    status.dataset.state = ["running", "complete"].includes(report?.status) ? "ready" : "waiting";
    status.textContent = states[report?.status] ?? "Laporan scanner belum tersedia.";
    if (!report) return;
    if (report.last_observed_ms) {
      status.textContent += ` · ${format(report.complete_samples)}/${format(report.quote_samples)} pemindaian lengkap · Terakhir ${date(report.last_observed_ms)} WIB`;
      if (report.delta_net_usdt == null) status.textContent += " · Nilai terakhir ditampilkan. Selisih menunggu harga lengkap.";
    }
    field("risk").textContent = `Tiap portofolio memakai ${format(report.order_limit_usdt)} USDT per BUY, maksimal ${format(report.max_daily_buys)} BUY dan ambang rugi ${format(report.max_daily_loss_usdt)} USDT per hari WIB. Satu posisi sekaligus, maksimal 15 menit jika bid mencukupi.`;
    field("fee").textContent = `Biaya ${percent(report.fee_bps)} per sisi`;
    field("equity").textContent = `Neto mencakup biaya dan nilai sisa aset pada bid. Drawdown dihitung dari puncak ekuitas dengan saldo awal ${format(report.initial_cash_usdt)} USDT. Kedua strategi diuji pada periode yang sama.`;
    comparison();
    renderMarkets();
    const decisions = report.decisions ?? [];
    const latest = decisions[0];
    field("latest").textContent = latest
      ? `${names[latest.arm]} · ${latest.action} ${latest.market} · ${date(latest.observed_ms)} WIB`
      : "Belum ada keputusan";
    field("history").hidden = !latest;
    field("decisions").replaceChildren(...decisions.map(decisionRow));
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  async function load() {
    window.clearTimeout(timer);
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    section.setAttribute("aria-busy", "true");
    field("refresh").disabled = true;
    let finished = false;
    try {
      const response = await fetch("/api/research/market-scanner", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Market scanner ${response.status}`);
      const payload = await response.json();
      if (controller.signal.aborted) return;
      report = payload.report;
      render();
      finished = ["complete", "incomplete"].includes(report?.status);
    } catch {
      if (controller.signal.aborted) return;
      field("status").dataset.state = "offline";
      field("status").textContent = report ? "Pembaruan gagal. Hasil terakhir masih tampil." : "Laporan scanner gagal dimuat. Coba segarkan.";
    } finally {
      request = null;
      section.setAttribute("aria-busy", "false");
      field("refresh").disabled = false;
      if (active() && !finished) timer = window.setTimeout(load, controller.signal.aborted ? 0 : 30_000);
    }
  }

  function updateVisibility() {
    if (active()) load();
    else {
      window.clearTimeout(timer);
      request?.abort();
    }
  }

  views.addEventListener("click", (event) => {
    const selected = event.target.closest("button[data-view]");
    if (!selected || !report) return;
    view = selected.dataset.view;
    for (const button of views.querySelectorAll("button")) button.setAttribute("aria-pressed", String(button === selected));
    field("markets").scrollLeft = 0;
    renderMarkets();
  });
  field("refresh").addEventListener("click", load);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

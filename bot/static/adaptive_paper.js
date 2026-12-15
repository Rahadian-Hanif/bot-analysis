(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("adaptive-paper");
  const field = (name) => document.getElementById(`adaptive-paper-${name}`);
  const selector = field("trade");
  const replay = field("replay");
  const endpoint = "/api/research/adaptive-paper";
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const quantity = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8 });
  const dateTime = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", dateStyle: "medium", timeStyle: "short",
  });
  const clock = new Intl.DateTimeFormat("id-ID", { timeZone: "Asia/Jakarta", timeStyle: "medium" });
  const states = {
    training: "Melatih model", waiting: "Menunggu awal uji", running: "Berjalan", stale: "Kutipan terlambat",
    complete: "Uji selesai", incomplete: "Uji selesai dengan data parsial", no_data: "Data pasar belum tersedia",
  };
  const models = { ready: "Model siap", training: "Pelatihan berjalan", insufficient_samples: "Sampel pelatihan belum cukup" };
  const regimes = { bullish: "Naik", bearish: "Turun", sideways: "Mendatar" };
  const names = { current: "Aturan pilot", adaptive: "AI adaptif" };
  let timer;
  let request;
  let replayRequest;
  let trades = [];

  function format(value, formatter = amount, unit = "") {
    if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
    return formatter.format(Number(value)) + unit;
  }

  function time(ms, formatter = dateTime) {
    return ms == null ? "—" : formatter.format(Number(ms));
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

  function cell(row, text, style = "") {
    const node = row.insertCell();
    node.className = style;
    node.textContent = text;
    return node;
  }

  function comparison({ arms, max_daily_buys }) {
    const current = arms?.current;
    const adaptive = arms?.adaptive;
    const metrics = [
      ["Neto (USDT)", "net_usdt"],
      ["Realisasi (USDT)", "realized_usdt"],
      ["Biaya (USDT)", "fees_usdt"],
      ["Drawdown maks.", "drawdown_pct"],
      ["BUY / SELL", "orders"],
      ["BUY hari ini", "daily_buys"],
    ];
    if (current?.buy_signals || adaptive?.buy_signals) metrics.push(["BUY dilewati", "skipped_buys"]);
    if (current?.daily_loss_halts || adaptive?.daily_loss_halts) metrics.push(["Hari kena batas rugi", "daily_loss_halts"]);
    if (current?.open_position_ms || adaptive?.open_position_ms) metrics.push(["Posisi (WIB)", "open_position_ms"]);
    field("rows").replaceChildren(...metrics.map(([label, key]) => {
      const row = document.createElement("tr");
      const heading = document.createElement("th");
      heading.scope = "row";
      heading.textContent = label;
      row.append(heading);
      for (const arm of [current, adaptive]) {
        const value = cell(row, "—", "number");
        if (!arm) continue;
        if (key === "net_usdt" || key === "realized_usdt") pnl(value, arm[key]);
        else if (key === "orders") value.textContent = `${format(arm.buys)} / ${format(arm.sells)}`;
        else if (key === "daily_buys") value.textContent = `${format(arm[key])} / ${format(max_daily_buys)}`;
        else if (key === "open_position_ms" && arm.open_position_ms) {
          value.textContent = arm.pending_exit ? "Menunggu SELL" : `Sejak ${time(arm.open_position_ms, clock)}`;
        } else value.textContent = format(arm[key], amount, key === "drawdown_pct" ? "%" : "");
      }
      return row;
    }));
    field("delta").hidden = current?.net_usdt == null || adaptive?.net_usdt == null;
    if (!field("delta").hidden) pnl(field("difference"), adaptive.net_usdt - current.net_usdt, " USDT");
  }

  function assessment({ model, assessment: score }) {
    const status = models[model?.status] ?? "Model belum tersedia";
    const samples = model?.samples != null ? ` · ${format(model.samples)} sampel` : "";
    const cutoff = model?.cutoff_ms ? ` · Data sebelum ${time(model.cutoff_ms)} WIB` : "";
    field("model").textContent = status + samples + cutoff;
    field("assessment").hidden = !score;
    field("candle").textContent = score ? `Candle berakhir ${time(Number(score.signal_ms) + 1)} WIB` : "Menunggu candle";
    if (!score) return;
    field("regime").textContent = regimes[score.regime] ?? "—";
    field("momentum").textContent = `Momentum 5m ${percent(score.momentum_bps)}`;
    field("volatility").textContent = percent(score.volatility_bps);
    field("filter").textContent = score.volatility_ok ? "Lolos filter" : "Belum lolos";
    field("probability").textContent = probability(score.probability);
    field("neighbors").textContent = score.neighbors ? `${format(score.neighbors)} pembanding` : "Belum dinilai";
    pnl(field("expected"), score.estimated_net_usdt, " USDT");
    field("required").textContent = `Estimasi impas +${percent(score.required_rise_bps)}`;
    field("reason").textContent = score.reason;
  }

  function decisionRow(decision) {
    const row = document.createElement("tr");
    cell(row, time(decision.observed_ms));
    cell(row, names[decision.arm]);
    const action = cell(row, decision.action);
    if (decision.price != null) {
      const fill = document.createElement("small");
      fill.className = "subtle";
      fill.textContent = `${format(decision.quantity, quantity)} BTC × ${format(decision.price)} USDT`;
      action.append(fill);
    }
    const reason = cell(row, decision.reason, "reason-cell");
    const score = decision.assessment;
    if (decision.arm === "adaptive" && score && ["BUY", "SKIP"].includes(decision.action)) {
      const detail = document.createElement("small");
      detail.className = "subtle";
      detail.textContent = `${regimes[score.regime] ?? "—"} · Volatilitas ${percent(score.volatility_bps)}`;
      if (score.neighbors) detail.textContent += ` · ${format(score.neighbors)} pembanding`;
      reason.append(detail);
    }
    cell(row, probability(decision.probability), "number");
    pnl(cell(row, "", "number"), decision.estimated_net_usdt);
    pnl(cell(row, "", "number"), decision.realized_usdt);
    return row;
  }

  function quoteRow(quote) {
    const row = document.createElement("tr");
    cell(row, time(quote.observed_ms, clock));
    cell(row, format(quote.bid), "number");
    cell(row, format(quote.bid_quantity, quantity), "number");
    cell(row, format(quote.ask), "number");
    cell(row, format(quote.ask_quantity, quantity), "number");
    pnl(cell(row, "", "number"), quote.net_usdt);
    return row;
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  async function read(url, controller) {
    const response = await fetch(url, {
      cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
    });
    if (response.status === 401) window.location.replace("/login");
    if (!response.ok) throw new Error(`API ${response.status}`);
    return response.json();
  }

  async function showReplay() {
    replayRequest?.abort();
    const trade = trades.find((item) => String(item.trade_id) === selector.value);
    const comparison = field("exit-comparison");
    comparison.hidden = true;
    if (!trade) {
      field("trade-summary").textContent = "";
      field("quotes").hidden = true;
      field("replay-status").hidden = true;
      return;
    }
    if (!replay.open || !active()) return;
    const summary = [`BUY ${format(trade.buy_price)} USDT`, `Puncak bersih ${format(trade.peak_net_usdt, signed, " USDT")}`];
    if (trade.closed_ms) {
      summary.push(`SELL ${format(trade.sell_price)} USDT pada ${time(trade.closed_ms)} WIB`,
        `Realisasi ${format(trade.realized_usdt, signed, " USDT")}`, trade.exit_reason);
    } else summary.push("Posisi terbuka");
    field("trade-summary").textContent = summary.filter(Boolean).join(" · ");
    if (trade.arm === "current" && trade.comparison_ms && trade.comparison_net_usdt != null) {
      comparison.hidden = false;
      comparison.textContent = [
        `Simulasi SELL adaptif pukul ${time(trade.comparison_ms, clock)} WIB untuk posisi pilot`,
        `Bersih ${format(trade.comparison_net_usdt, signed, " USDT")}`,
        trade.comparison_reason,
        "Hasil ini hanya untuk perbandingan dan dikecualikan dari P&L kedua strategi.",
      ].filter(Boolean).join(" · ");
    }
    const controller = new AbortController();
    replayRequest = controller;
    const message = field("replay-status");
    const table = field("quotes");
    if (table.dataset.trade !== selector.value) {
      table.hidden = true;
      table.scrollTop = 0;
    }
    message.hidden = !table.hidden;
    message.textContent = "Memuat kutipan…";
    try {
      const { quotes } = await read(`${endpoint}/replay/${trade.trade_id}`, controller);
      if (controller.signal.aborted) return;
      field("quote-rows").replaceChildren(...quotes.map(quoteRow));
      table.dataset.trade = selector.value;
      table.hidden = !quotes.length;
      message.hidden = !table.hidden;
      message.textContent = "Belum ada kutipan untuk posisi ini.";
    } catch {
      if (controller.signal.aborted) return;
      message.hidden = false;
      message.textContent = "Kutipan gagal dimuat. Coba segarkan.";
    }
  }

  function renderTrades(items) {
    trades = items;
    field("count").textContent = trades.length ? `${format(trades.length)} posisi` : "Belum ada BUY";
    field("picker").hidden = !trades.length;
    const selected = selector.value;
    if (selector.options.length !== trades.length + 1 ||
        trades.some((trade, i) => selector.options[i + 1].value !== String(trade.trade_id))) {
      selector.replaceChildren(new Option("Pilih posisi…", ""), ...trades.map((trade) =>
        new Option(`${names[trade.arm]} · ${time(trade.opened_ms)}`, String(trade.trade_id))));
      selector.value = trades.some((trade) => String(trade.trade_id) === selected) ? selected : "";
    }
    showReplay();
  }

  function render(report) {
    const status = field("status");
    field("report").hidden = !report;
    field("period").textContent = report ? `${time(report.started_ms)} – ${time(report.ends_ms)} WIB` : "";
    status.dataset.state = report?.status === "running" ? "ready" : "waiting";
    status.textContent = states[report?.status] ?? "Laporan uji paper belum tersedia.";
    if (!report) return;
    if (report.last_observed_ms) {
      status.textContent += ` · ${format(report.quote_samples)} kutipan · Terakhir ${time(report.last_observed_ms)} WIB`;
    }
    if (report.missing_context_samples > 0) {
      status.textContent += ` · ${format(report.missing_context_samples)} kutipan tanpa data candle tertutup`;
    }
    field("risk").textContent = `${format(report.order_limit_usdt)} USDT per BUY · Maks. ${format(report.max_daily_buys)} BUY/hari WIB · Ambang rugi ${format(report.max_daily_loss_usdt)} USDT/hari · Biaya ${percent(report.fee_bps)} per sisi`;
    field("capital").textContent = format(report.initial_cash_usdt);
    comparison(report.last_observed_ms ? report : { arms: null });
    assessment(report);
    const decisions = report.decisions ?? [];
    const latest = decisions[0];
    field("latest").textContent = latest
      ? `${names[latest.arm]} · ${latest.action} · ${time(latest.observed_ms)} WIB`
      : "Belum ada keputusan";
    field("history").hidden = !decisions.length;
    field("decisions").replaceChildren(...decisions.map(decisionRow));
    renderTrades(report.trades ?? []);
  }

  async function load() {
    window.clearTimeout(timer);
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    field("refresh").disabled = true;
    section.setAttribute("aria-busy", "true");
    let finished = false;
    try {
      const { report } = await read(endpoint, controller);
      if (controller.signal.aborted) return;
      render(report);
      finished = ["complete", "incomplete"].includes(report?.status);
    } catch {
      if (controller.signal.aborted) return;
      field("status").dataset.state = "offline";
      field("status").textContent = field("report").hidden
        ? "Laporan gagal dimuat. Coba segarkan." : "Pembaruan gagal. Hasil terakhir masih tampil.";
    } finally {
      request = null;
      field("refresh").disabled = false;
      section.setAttribute("aria-busy", "false");
      if (active() && !finished) timer = window.setTimeout(load, controller.signal.aborted ? 0 : 60_000);
    }
  }

  function updateVisibility() {
    if (active()) load();
    else {
      window.clearTimeout(timer);
      request?.abort();
      replayRequest?.abort();
    }
  }

  selector.addEventListener("change", showReplay);
  replay.addEventListener("toggle", showReplay);
  field("refresh").addEventListener("click", load);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

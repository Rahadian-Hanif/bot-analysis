(() => {
  "use strict";

  const panel = document.getElementById("live-trading-view");
  const btcReports = document.getElementById("trading-btc-reports");
  const section = document.getElementById("live-shadow");
  const field = (name) => document.getElementById(`live-shadow-${name}`);
  const refresh = field("refresh");
  const message = field("message");
  const content = field("report");
  const dates = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8, signDisplay: "exceptZero" });
  const decimal = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8 });
  const short = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 2 });
  const states = {
    waiting: "Menunggu posisi pilot BTC.",
    sampling: "Memantau bid dan volume BTC.",
    settling: "Menunggu konfirmasi hasil transaksi.",
    quote_unavailable: "Bid atau volume BTC sementara tidak tersedia. AI tetap mencatat sinyal BUY.",
    stale: "Data bid terlambat. AI tetap mencatat sinyal BUY.",
    observer_stale: "Pengamat belum memperbarui data. Laporan terakhir masih ditampilkan.",
    unavailable: "Data audit SELL belum tersedia. AI tetap mencatat sinyal BUY.",
  };
  const exits = {
    open: "Posisi terbuka",
    triggered: "Target tercapai, menunggu SELL",
    matched: "Target tercapai",
    fallback: "Target belum tercapai, ikut SELL aktual",
    unmatched: "Tidak dapat dibandingkan",
    missing: "Data bid tidak cukup",
  };
  const ratings = {
    insufficient_samples: "Sampel belum cukup",
    unavailable: "Skor belum tersedia",
    missing_features: "Data sinyal kurang",
    below_profit_rate: "Tingkat untung rendah",
    nonpositive_expected_net: "Estimasi bersih ≤ 0",
    would_buy: "Lolos simulasi",
  };
  let request;
  let timer;

  function format(value, formatter = decimal, unit = "") {
    if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
    return formatter.format(Number(value)) + unit;
  }

  function date(value) {
    return format(value, dates);
  }

  function status(text, state = "") {
    if (message.textContent !== text) message.textContent = text;
    message.dataset.state = state;
  }

  function pnl(node, value) {
    node.textContent = format(value, signed, " USDT");
    node.classList.add("pnl-value");
    node.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "";
  }

  function cell(row, text, ...details) {
    const node = row.insertCell();
    node.textContent = text;
    for (const detail of details.filter(Boolean)) {
      const note = document.createElement("small");
      note.className = "execution";
      note.textContent = detail;
      node.append(note);
    }
    return node;
  }

  function netCell(row, value) {
    const node = row.insertCell();
    node.className = "number";
    pnl(node, value);
  }

  function positionRow(item) {
    const row = document.createElement("tr");
    cell(row, date(item.opened_ms), item.closed_ms && `SELL ${date(item.sold_ms ?? item.closed_ms)}`,
      item.quantity_btc && format(item.quantity_btc, decimal, " BTC"),
      item.status === "unmatched" && `Aktual ${format(item.actual_quantity_btc, decimal, " BTC")}`);
    const samples = `${format(item.samples)} kutipan`;
    const target = item.target_ms ? `Bid ${format(item.bid, decimal, " USDT")} · ` : "";
    cell(row, exits[item.status] ?? "—", item.target_ms && date(item.target_ms), target + samples);
    netCell(row, item.actual_net_usdt);
    netCell(row, item.shadow_net_usdt);
    netCell(row, item.delta_net_usdt);
    netCell(row, item.stressed_net_usdt);
    return row;
  }

  function signalRow(item) {
    const row = document.createElement("tr");
    const score = item.score ?? {};
    const scored = score.comparable_positions > 0 && score.loss_rate_pct != null && score.profit_rate_pct != null;
    cell(row, date(item.signal_ms), item.observed_ms && `Diamati ${date(item.observed_ms)}`);
    const unfilled = item.action === "BUY" && item.has_fill === false;
    cell(row, [item.action, item.order_status].filter(Boolean).join(" · ") || "—", unfilled && "Tanpa fill", item.reason);
    const context = [];
    if (scored) context.push(`${format(score.comparable_positions)} pembanding`);
    if (item.spread_bps != null) context.push(`Spread ${format(item.spread_bps, short, " bps")}`);
    if (item.required_rise_bps != null) context.push(`Perlu naik ${format(item.required_rise_bps, short, " bps")}`);
    cell(row, ratings[score.status] ?? (scored ? "Dinilai" : "Skor belum tersedia"), context.join(" · "));
    const rates = [score.loss_rate_pct, score.profit_rate_pct].map(value => format(value, short, "%"));
    cell(row, scored ? rates.join(" · ") : "—",
      scored && `Rugi rata-rata ${format(score.mean_loss_usdt, decimal, " USDT")}`,
      scored && `Terbesar ${format(score.worst_loss_usdt, decimal, " USDT")}`).className = "number";
    netCell(row, scored ? score.expected_net_usdt : null);
    netCell(row, item.actual_net_usdt);
    return row;
  }

  function renderSell(report) {
    const { sell } = report;
    const rows = sell.rows ?? [];
    field("coverage").textContent = `${format(sell.matched)} dari ${format(sell.positions)} posisi dibandingkan · ${format(sell.triggered)} mencapai target`;
    pnl(field("actual"), sell.matched > 0 ? sell.actual_net_usdt : null);
    pnl(field("simulated"), sell.matched > 0 ? sell.shadow_net_usdt : null);
    pnl(field("delta"), sell.matched > 0 ? sell.delta_net_usdt : null);
    field("outcomes").textContent = sell.matched > 0
      ? [sell.better, sell.tied, sell.worse].map(value => format(value)).join(" · ") : "—";
    const target = format(report.target_usdt, decimal, " USDT");
    const fee = format(report.fee_bps, decimal, " bps");
    const slip = format(report.slippage_bps, decimal, " bps");
    field("rule").textContent = `Simulasi memakai bid pertama yang masih segar, volumenya cukup dan labanya ≥ ${target} setelah biaya BUY dan estimasi biaya SELL ${fee}. Tanpa pemicu, simulasi mengikuti SELL aktual jika data cukup. Total hanya untuk posisi tertutup dengan jumlah BTC pilot yang sama, tanpa sisa lama. Slippage ${slip} hanya skenario tambahan.`;
    field("positions").replaceChildren(...rows.map(positionRow));
    field("sell-table").hidden = !rows.length;
    field("sell-empty").hidden = rows.length > 0;
  }

  function renderRisk({ model, risk }) {
    const signals = risk.signals ?? [];
    field("scored").textContent = `${format(risk.scored)} dari ${format(risk.total)} sinyal dinilai`;
    const progress = field("progress");
    progress.hidden = !(model.status === "insufficient_samples" && model.examples != null && model.min_examples > 0);
    if (!progress.hidden) {
      progress.max = model.min_examples;
      progress.value = model.examples;
    }
    const outcomes = `${format(model.wins)} untung · ${format(model.losses)} rugi · ${format(model.breakeven)} impas`;
    const state = model.status === "ready" ? "Model siap" : "Mengumpulkan sampel";
    field("model").textContent = model.status === "unavailable" ? "Model sementara tidak tersedia."
      : `${state} · ${format(model.closed_positions)} posisi pilot selesai · ${format(model.examples)} sampel latih · ${outcomes}`;
    const each = format(model.min_class_examples);
    const minimum = `Minimum ${format(model.min_examples)} posisi dengan sedikitnya ${each} untung dan ${each} rugi atau impas. `;
    field("training").textContent = (model.status === "insufficient_samples" ? minimum : "")
      + "Data latih diperbarui pukul 00.00 WIB dari maksimal 60 posisi terakhir. Persentase rugi dan untung dihitung dari 10 posisi paling mirip setelah biaya. Sinyal tanpa data lengkap tidak dinilai.";
    field("signals").replaceChildren(...signals.map(signalRow));
    field("risk-table").hidden = !signals.length;
    field("risk-empty").hidden = signals.length > 0;
  }

  function render(report) {
    if (!report) {
      content.hidden = true;
      status("Menunggu laporan pertama Live SELL Shadow dan Live AI Risk Scoring.");
      return;
    }
    const warning = ["quote_unavailable", "stale", "observer_stale", "unavailable"].includes(report.status);
    status(states[report.status] ?? states.unavailable, warning ? "warning" : "");
    field("period").textContent = `Mulai ${date(report.started_ms)} WIB · Pemeriksaan terakhir ${date(report.last_poll_ms)} WIB · Interval bid ${format(report.poll_seconds, decimal, " detik")}`;
    renderSell(report);
    renderRisk(report);
    content.hidden = false;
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
      const response = await fetch("/api/trading/live/shadow", { cache: "no-store", signal });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const payload = await response.json();
      if (!controller.signal.aborted) render(payload.report);
    } catch {
      if (!controller.signal.aborted) status(content.hidden ? "Laporan pengamatan sementara tidak tersedia."
        : "Pembaruan gagal. Laporan terakhir masih ditampilkan.", "error");
    } finally {
      if (request === controller) {
        request = null;
        refresh.disabled = false;
        section.setAttribute("aria-busy", "false");
        if (active()) timer = window.setTimeout(load, 30000);
      }
    }
  }

  function updateVisibility() {
    if (active()) {
      load();
    } else {
      window.clearTimeout(timer);
      request?.abort();
      request = null;
      refresh.disabled = false;
      section.setAttribute("aria-busy", "false");
    }
  }

  refresh.addEventListener("click", load);
  btcReports.addEventListener("toggle", updateVisibility);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

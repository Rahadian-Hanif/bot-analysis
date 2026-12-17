(() => {
  "use strict";

  const panel = document.getElementById("live-trading-view");
  const btcReports = document.getElementById("trading-btc-reports");
  const section = document.getElementById("live-watch");
  const field = name => document.getElementById("live-watch-" + name);
  const refresh = field("refresh");
  const status = field("status");
  const dates = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 6 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 6, signDisplay: "exceptZero" });
  const btc = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8 });
  const worker = {
    active: "Aktif", paused: "BUY dijeda", disabled: "Live nonaktif", halted: "Batas rugi tercapai",
    pending: "Order menunggu konfirmasi", stale: "Pembaruan bot terlambat", error: "Gangguan pada bot",
  };
  const exitState = {
    waiting: "Menunggu pemeriksaan", holding: "Menunggu SELL", settling: "Menunggu konfirmasi",
    matched: "Sebanding", unmatched: "Tidak sebanding", missing: "Data kurang",
  };
  let request;
  let timer;

  function format(value, formatter = amount, unit = "") {
    if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
    return formatter.format(Number(value)) + unit;
  }

  const date = value => format(value, dates);
  const usdt = value => format(value, amount, " USDT");
  const limit = value => value == null ? "tanpa batas" : format(value);

  function pnl(node, value, unit = "") {
    node.classList.add("pnl-value");
    node.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "";
    node.textContent = format(value, signed, unit);
  }

  function note(node, text) {
    if (!text) return;
    const detail = document.createElement("small");
    detail.className = "execution";
    detail.textContent = text;
    node.append(detail);
  }

  function renderRisk({ risk, started_ms, last_poll_ms, status: observation }) {
    const mode = risk.pilot ? "Pilot BTC" : "BTC";
    const observer = observation === "running" ? "" : observation === "stale"
      ? " · Pembaruan pengamat terlambat" : " · Menunggu pengamat";
    status.textContent = mode + " · " + (worker[risk.status] ?? "Status belum tersedia") + observer;
    status.dataset.state = ["stale", "error", "halted"].includes(risk.status) ? "offline"
      : risk.status === "active" && !observer ? "ready" : "waiting";
    field("buys").textContent = format(risk.daily_buy_orders) + " / " + limit(risk.max_daily_buy_orders);
    field("quota").textContent = (risk.remaining_buys != null ? "Sisa " + format(risk.remaining_buys) + " · " : "")
      + "Batas umum " + limit(risk.configured_max_daily_buy_orders);
    pnl(field("pnl"), risk.daily_pnl_usdt, " USDT");
    field("limit").textContent = "Ambang rugi " + usdt(risk.max_daily_loss_usdt);
    field("headroom").textContent = usdt(risk.loss_headroom_usdt);
    field("stop").textContent = "Stop-loss " + format(risk.stop_loss_pct, amount, "%");
    field("exposure").textContent = usdt(risk.exposure_usdt);
    field("quantity").textContent = format(risk.quantity_btc, btc, " BTC") + (risk.dust ? " · Di bawah minimum jual" : "");
    const reference = !risk.reference_ready
      ? "Bot belum menetapkan ekuitas awal hari ini (WIB). P&L dan jarak ke ambang menunggu evaluasi risiko berikutnya."
      : risk.daily_pnl_usdt == null ? "P&L harian belum dapat dihitung dari data terkini."
      : "P&L mengukur perubahan ekuitas sejak acuan harian bot (WIB) dengan cadangan biaya. Eksposur termasuk sisa BTC.";
    field("reference").textContent = "Maks. " + usdt(risk.order_limit_usdt) + " per BUY. " + reference;
    field("updated").textContent = [
      "Bot " + date(risk.heartbeat_ms), risk.bid != null && "Bid " + usdt(risk.bid) + " pada " + date(risk.quote_ms),
      started_ms && "Pemantauan sejak " + date(started_ms), last_poll_ms && "Diperbarui " + date(last_poll_ms),
    ].filter(Boolean).join(" · ") + " WIB";
  }

  function decision(item) {
    const row = document.createElement("li");
    row.dataset.source = item.source;
    const trend = item.trend === "up" ? "naik" : item.trend === "down" ? "belum naik" : "—";
    const candle = (item.signal_ms + 1) % 300000 === 0;
    const order = { filled: "Terisi", pending: "Menunggu", rejected: "Ditolak", canceled: "Dibatalkan", expired: "Kedaluwarsa" };
    const parts = [
      [date(item.signal_ms), item.source === "worker" ? "Bot" : "Pengamat"],
      [(candle ? "5m · " : "") + (item.signal ?? "—"), candle && "Tren 15m " + trend],
      [item.action === "UNKNOWN" ? "Belum jelas" : item.action, order[item.order_status] ?? item.order_status],
      [item.reason],
    ];
    for (const [text, detail] of parts) {
      const node = document.createElement("span");
      node.textContent = text || "—";
      note(node, detail);
      row.append(node);
    }
    return row;
  }

  function renderTracker(tracker) {
    const counts = tracker?.counts;
    field("counts").textContent = counts ? "24 jam terakhir · " + format(counts.candles) + " candle · "
      + format(counts.buy_signals) + " sinyal BUY · " + format(counts.trend_down) + " tren belum naik · "
      + format(counts.missing) + " data kurang" : "";
    const rows = tracker?.rows ?? [];
    const buy = tracker?.last_buy;
    const last = field("last-buy");
    last.hidden = !buy || rows.some(row => row.signal_ms === buy.signal_ms);
    if (!last.hidden) {
      last.textContent = "Sinyal BUY terakhir · " + date(buy.signal_ms) + " WIB · "
        + (buy.source === "worker" ? "Bot" : "Pengamat") + " · " + buy.action + " · " + buy.reason;
    }
    field("no-decisions").hidden = rows.length > 0;
    field("decisions").hidden = !rows.length;
    field("decisions").replaceChildren(...rows.map(decision));
  }

  function position(item) {
    const row = document.createElement("tr");
    const opened = row.insertCell();
    opened.dataset.caption = "BUY (WIB)";
    opened.textContent = date(item.opened_ms);
    if (!item.opened_ms) note(opened, "Menunggu konfirmasi");
    const actual = row.insertCell();
    actual.dataset.caption = "Aktual (USDT)";
    actual.className = "number";
    pnl(actual, item.actual_net_usdt);
    note(actual, item.actual_ms && "SELL " + date(item.actual_ms));
    for (const key of ["30", "45"]) {
      const result = item[key];
      const cell = row.insertCell();
      cell.dataset.caption = "Simulasi " + key + " menit";
      const value = document.createElement("span");
      pnl(value, result?.shadow_net_usdt);
      cell.append(value);
      if (result?.delta_net_usdt != null) note(cell, "Δ " + format(result.delta_net_usdt, signed));
      note(cell, exitState[result?.status] ?? "Menunggu");
      note(cell, result?.exit_ms && "SELL " + date(result.exit_ms));
      note(cell, result?.reason);
      const fixed = result?.fixed_net_usdt != null ? format(result.fixed_net_usdt, signed)
        : result?.fixed_status === "missing" ? "data kurang" : "menunggu";
      note(cell, "Tahan penuh " + fixed);
    }
    return row;
  }

  function renderExits(exits) {
    const rows = exits?.rows ?? [];
    field("positions").textContent = exits ? format(exits.positions) + " posisi pilot" : "";
    field("no-exits").hidden = !!exits?.positions;
    field("comparison").hidden = !exits?.positions;
    if (!exits?.positions) return;
    const table = field("summary");
    table.replaceChildren();
    function metric(label, show) {
      const row = table.insertRow();
      const heading = document.createElement("th");
      heading.scope = "row";
      heading.textContent = label;
      row.append(heading);
      for (const key of ["30", "45"]) {
        const cell = row.insertCell();
        cell.className = "number";
        show(cell, exits.arms[key]);
      }
    }
    metric("Posisi sebanding", (cell, a) => { cell.textContent = format(a.matched); });
    metric("Aktual (USDT)", (cell, a) => pnl(cell, a.matched ? a.actual_net_usdt : null));
    metric("Simulasi (USDT)", (cell, a) => pnl(cell, a.matched ? a.shadow_net_usdt : null));
    metric("Selisih (USDT)", (cell, a) => pnl(cell, a.matched ? a.delta_net_usdt : null));
    metric("Lebih baik / sama / lebih buruk", (cell, a) => {
      cell.textContent = a.matched ? [a.better, a.tied, a.worse].map(v => format(v)).join(" / ") : "—";
    });
    field("rows").replaceChildren(...rows.map(position));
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
      const response = await fetch("/api/trading/live/watch", { cache: "no-store", signal });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error("HTTP " + response.status);
      const report = await response.json();
      if (controller.signal.aborted) return;
      renderRisk(report);
      renderTracker(report.tracker);
      renderExits(report.exits);
      field("data").hidden = false;
    } catch {
      if (controller.signal.aborted) return;
      status.dataset.state = "offline";
      status.textContent = "Pemantauan live gagal dimuat. Coba segarkan.";
      field("data").hidden = true;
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
  }

  refresh.addEventListener("click", load);
  btcReports.addEventListener("toggle", updateVisibility);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

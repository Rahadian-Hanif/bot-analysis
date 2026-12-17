(() => {
  "use strict";

  const node = (name) => document.getElementById(`live-report-${name}`);
  const tab = document.getElementById("live-trading-view");
  const btcReports = document.getElementById("trading-btc-reports");
  const refresh = node("refresh");
  const reports = [
    { name: "decisions", columns: 4, render: renderDecisions },
    { name: "evaluation", columns: 8, render: renderEvaluation },
    { name: "execution", columns: 7, render: renderExecution },
    { name: "settings-history", columns: 5, render: renderSettingsHistory },
  ];
  const dateFormat = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
  const count = new Intl.NumberFormat("id-ID");
  const price = new Intl.NumberFormat("id-ID", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const percent = new Intl.NumberFormat("id-ID", { style: "percent", maximumFractionDigits: 4 });
  const fee = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8 });
  const signedBps = new Intl.NumberFormat("id-ID", { signDisplay: "exceptZero", maximumFractionDigits: 2 });
  const seconds = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 2 });
  const actions = { BUY: "Beli", SELL: "Jual", HOLD: "Tahan", SKIP: "Lewati" };
  const orderStatus = {
    pending: "Menunggu hasil", processing: "Diproses", new: "Diterima", partial: "Terisi sebagian",
    filled: "Terisi", rejected: "Ditolak", expired: "Kedaluwarsa", canceled: "Dibatalkan",
    closed_without_record: "Ditutup di bot",
  };
  const settingsFields = [
    ["enabled", "Mode live", (value) => value ? "Aktif" : "Dijeda"],
    ["buy_paused", "Jeda BUY", (value) => value ? "Aktif" : "Nonaktif"],
    ["order_limit_usdt", "Batas per BUY", (value) => `${decimal(value)} USDT`],
    ["max_daily_loss_usdt", "Batas rugi harian", (value) => value === null ? "Bawaan server" : `${decimal(value)} USDT`],
    ["max_daily_buy_orders", "Maksimum BUY harian", (value) => value === null ? "Tanpa batas" : count.format(value)],
  ];
  let request;
  let timer;

  function date(value) {
    return Number.isFinite(value) ? dateFormat.format(value) : "—";
  }

  function decimal(value, signed = false) {
    if (typeof value !== "string" || !/^-?\d+(?:\.\d+)?$/.test(value)) return "—";
    if (!/[1-9]/.test(value)) return "0";
    const [whole, fraction = ""] = value.split(".");
    const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ".");
    const digits = fraction.replace(/0+$/, "");
    const sign = signed && !value.startsWith("-") ? "+" : "";
    return `${sign}${grouped}${digits ? `,${digits}` : ""}`;
  }

  function pnl(value) {
    const amount = decimal(value, true);
    return amount === "—" ? amount : `${amount} USDT`;
  }

  function rate(bps) {
    return typeof bps === "string" && Number.isFinite(Number(bps)) ? percent.format(Number(bps) / 10_000) : "—";
  }

  function addCell(row, value, className = "") {
    const cell = row.insertCell();
    cell.className = className;
    cell.textContent = value;
    return cell;
  }

  function addDetail(cell, value) {
    const detail = document.createElement("small");
    detail.className = "execution";
    detail.textContent = value;
    cell.append(detail);
  }

  function actionCell(row, value) {
    const badge = document.createElement("span");
    badge.className = "action";
    badge.dataset.action = value;
    badge.textContent = actions[value] ?? "—";
    row.insertCell().append(badge);
  }

  function emptyTable(name, columns, message) {
    const row = document.createElement("tr");
    const cell = addCell(row, message, "table-empty");
    cell.colSpan = columns;
    node(`${name}-body`).replaceChildren(row);
  }

  function setStatus(name, message = "") {
    const status = node(`${name}-status`);
    status.textContent = message;
    status.dataset.state = message ? "error" : "";
    status.hidden = !message;
  }

  function renderDecisions({ decisions, cost_policy: policy }) {
    const policyNote = node("cost-policy");
    policyNote.hidden = !policy;
    if (policy) {
      policyNote.textContent = `BUY dilewati jika bid perlu naik lebih dari ${rate(policy.max_rise_bps)} untuk impas. `
        + `Perkiraan memakai biaya ${rate(policy.fee_bps)} dan cadangan slippage ${rate(policy.slippage_bps)} per sisi, serta spread saat keputusan diambil.`;
    }
    if (!decisions.length) {
      emptyTable("decisions", 4, "Belum ada keputusan live tercatat.");
      return;
    }
    const rows = document.createDocumentFragment();
    for (const decision of decisions) {
      const row = document.createElement("tr");
      addCell(row, date(decision.candle_close));
      actionCell(row, decision.signal);
      actionCell(row, decision.action);
      const reason = addCell(row, decision.reason, "reason-cell");
      if (decision.entry_cost) {
        const cost = decision.entry_cost;
        const estimate = document.createElement("small");
        estimate.className = "execution";
        estimate.textContent = `Perkiraan bid impas ${price.format(Number(cost.break_even_bid))} USDT/BTC. `
          + `Perlu naik ${rate(cost.required_rise_bps)} dari bid saat itu, batas ${rate(cost.max_rise_bps)}.`;
        const breakdown = document.createElement("small");
        breakdown.className = "execution";
        breakdown.textContent = `Spread ${rate(cost.spread_bps)} · Biaya ${rate(cost.fee_bps)} per sisi · Slippage ${rate(cost.slippage_bps)} per sisi`;
        reason.append(estimate, breakdown);
      }
      rows.append(row);
    }
    node("decisions-body").replaceChildren(rows);
  }

  function renderEvaluation(data) {
    node("summary").hidden = !data.live_fills;
    if (!data.live_fills) {
      emptyTable("evaluation", 8, "Belum ada hasil eksekusi live untuk dievaluasi.");
      return;
    }

    const windowNote = node("window");
    const hasWindow = Number.isFinite(data.window_start_ms) && Number.isFinite(data.window_end_ms);
    windowNote.hidden = !hasWindow;
    if (hasWindow) windowNote.textContent = `${date(data.window_start_ms)} – ${date(data.window_end_ms)} WIB`;
    node("matched-fills").textContent = `${count.format(data.matched_fills)} dari ${count.format(data.live_fills)} terisi`;
    node("live-pnl").textContent = pnl(data.matched_live_pnl_usdt);
    node("paper-pnl").textContent = pnl(data.matched_paper_pnl_usdt);

    const basis = [
      "Padanan memakai candle dan sisi yang sama.",
      data.comparable_closes
        ? `Laba/rugi dihitung dari ${count.format(data.comparable_closes)} penutupan sepadan pada ukuran BTC yang sama.`
        : "Menunggu penutupan posisi yang sepadan untuk membandingkan laba/rugi.",
    ];
    if (data.missing_paper_fees) basis.push(`Biaya paper belum tersedia untuk ${count.format(data.missing_paper_fees)} order.`);
    if (data.history_truncated) basis.push("Analisis dibatasi pada 200 order live terbaru.");
    if (data.orders.length < data.live_fills) basis.push(`Tabel menampilkan ${count.format(data.orders.length)} order terisi terbaru.`);
    node("basis").textContent = basis.join(" ");

    const rows = document.createDocumentFragment();
    for (const order of data.orders) {
      const row = document.createElement("tr");
      addCell(row, date(order.candle_close));
      actionCell(row, order.side);
      addCell(row, decimal(order.executed_qty_btc), "number");
      addCell(row, decimal(order.live_price_usdt), "number");
      addCell(row, decimal(order.paper_price_usdt), "number");
      addCell(row, decimal(order.live_fee_usdt), "number");
      addCell(row, decimal(order.paper_fee_usdt), "number");
      addCell(row, decimal(order.slippage_bps, true), "number");
      rows.append(row);
    }
    node("evaluation-body").replaceChildren(rows);
  }

  function formattedNumber(value, formatter) {
    return typeof value === "string" && /^-?\d+(?:\.\d+)?$/.test(value) && Number.isFinite(Number(value))
      ? formatter.format(Number(value)) : "—";
  }

  function duration(value) {
    if (!Number.isFinite(value) || value < 0) return "—";
    return value < 1000 ? `${count.format(value)} ms` : `${seconds.format(value / 1000)} dtk`;
  }

  function renderExecution({ orders }) {
    if (!orders.length) {
      emptyTable("execution", 7, "Belum ada order untuk dievaluasi.");
      return;
    }
    const rows = document.createDocumentFragment();
    for (const order of orders) {
      const row = document.createElement("tr");
      addCell(row, date(order.created_ms));
      actionCell(row, order.side);
      const status = addCell(row, orderStatus[order.status] ?? "—");
      if (order.order_id || order.client_id) addDetail(status, `ID ${order.order_id || order.client_id}`);
      const codes = [];
      if (Number.isInteger(order.submission_http_status)) codes.push(`HTTP ${order.submission_http_status}`);
      if (Number.isInteger(order.submission_exchange_code)) codes.push(`Tokocrypto ${order.submission_exchange_code}`);
      if (codes.length) addDetail(status, codes.join(" · "));
      if (order.message) addDetail(status, order.message);
      const timing = addCell(row, `Sinyal → kirim ${duration(order.signal_to_send_ms)}`);
      addDetail(timing, `Kirim → terisi ${duration(order.send_to_fill_ms)}`);
      const prices = addCell(row, `Limit ${formattedNumber(order.limit_price_usdt, price)}`, "number");
      addDetail(prices, `Terisi ${formattedNumber(order.fill_price_usdt, price)}`);
      addCell(row, formattedNumber(order.price_difference_bps, signedBps), "number");
      const fees = addCell(row, `Estimasi ${formattedNumber(order.estimated_fee_usdt, fee)}`, "number");
      addDetail(fees, `Aktual ${formattedNumber(order.actual_fee_usdt, fee)}`);
      rows.append(row);
    }
    node("execution-body").replaceChildren(rows);
  }

  function renderSettingsHistory({ changes }) {
    const rows = document.createDocumentFragment();
    for (const change of changes) {
      for (const [key, label, format] of settingsFields) {
        const before = format(change.before[key]);
        const after = format(change.after[key]);
        if (before === after) continue;
        const row = document.createElement("tr");
        addCell(row, date(change.changed_ms));
        addCell(row, change.actor);
        addCell(row, label);
        addCell(row, before);
        addCell(row, after);
        rows.append(row);
      }
    }
    if (rows.hasChildNodes()) node("settings-history-body").replaceChildren(rows);
    else emptyTable("settings-history", 5, "Belum ada perubahan pengaturan tercatat.");
  }

  function active() {
    return !tab.hidden && document.visibilityState !== "hidden";
  }

  async function load(report, controller, signal) {
    try {
      const response = await fetch(`/api/trading/live/${report.name}`, { cache: "no-store", signal });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        controller.abort();
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      if (controller.signal.aborted) return;
      report.render(data);
      setStatus(report.name);
      report.loaded = true;
    } catch {
      if (controller.signal.aborted) return;
      const message = "Laporan ini sementara tidak tersedia. Coba segarkan.";
      if (report.loaded) setStatus(report.name, message);
      else emptyTable(report.name, report.columns, message);
    }
  }

  async function loadReports() {
    if (!active() || request) return;
    window.clearTimeout(timer);
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]);
    request = controller;
    refresh.disabled = true;
    try {
      const visible = reports.filter(report => btcReports.open || report.name === "settings-history");
      await Promise.all(visible.map(report => load(report, controller, signal)));
    } finally {
      if (request === controller) {
        request = null;
        refresh.disabled = false;
        if (active() && !controller.signal.aborted) timer = window.setTimeout(loadReports, 30000);
      }
    }
  }

  function updateVisibility() {
    if (active()) {
      loadReports();
    } else {
      window.clearTimeout(timer);
      request?.abort();
      request = null;
      refresh.disabled = false;
    }
  }

  refresh.addEventListener("click", loadReports);
  function reloadReports() {
    request?.abort();
    request = null;
    loadReports();
  }
  btcReports.addEventListener("toggle", reloadReports);
  tab.addEventListener("live:settings-saved", reloadReports);
  tab.addEventListener("dashboard:tab-activated", updateVisibility);
  tab.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

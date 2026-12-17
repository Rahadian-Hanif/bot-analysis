(() => {
  "use strict";

  const panel = document.getElementById("live-trading-view");
  const btcReports = document.getElementById("trading-btc-reports");
  const journal = document.getElementById("live-journal");
  const refresh = document.getElementById("live-journal-refresh");
  const message = document.getElementById("live-journal-message");
  const table = document.getElementById("live-journal-table");
  const positionsBody = document.getElementById("live-journal-positions");
  const dates = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
  const bitcoins = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 12 });
  const prices = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const quote = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8 });
  const pnl = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8, signDisplay: "exceptZero" });
  const positionLabels = {
    open: "Terbuka", partially_sold: "Terjual sebagian", closed: "Selesai", carried: "Sisa diteruskan",
    fees_pending: "Biaya menunggu konfirmasi", unreconciled: "Belum direkonsiliasi",
  };
  const orderLabels = {
    filled: "Terisi", partial: "Terisi sebagian", expired: "Kedaluwarsa", canceled: "Dibatalkan", pending: "Menunggu hasil",
    rejected: "Ditolak", closed_without_record: "Ditutup di bot",
  };
  const expanded = new Set();
  let signature;
  let request;
  let timer;

  function numeric(value) {
    if (value === null || value === undefined || value === "") return null;
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }

  function amount(value, formatter, unit) {
    const number = numeric(value);
    return number === null ? "—" : `${formatter.format(number)} ${unit}`;
  }

  function date(timestamp) {
    return Number.isFinite(timestamp) ? dates.format(timestamp) : "—";
  }

  function status(text, state = "") {
    if (message.textContent !== text) message.textContent = text;
    message.dataset.state = state;
    message.hidden = !text;
  }

  function cell(row, text, className = "") {
    const node = row.insertCell();
    node.className = className;
    node.textContent = text;
    return node;
  }

  function detail(node, text) {
    if (!text) return;
    const note = document.createElement("small");
    note.className = "execution";
    note.textContent = text;
    node.append(note);
  }

  function fees(node, base, usdt, pending = false) {
    const lines = [];
    if (numeric(base) !== null && (numeric(base) !== 0 || numeric(usdt) === null)) lines.push(amount(base, bitcoins, "BTC"));
    if (numeric(usdt) !== null && (numeric(usdt) !== 0 || !lines.length)) lines.push(amount(usdt, quote, "USDT"));
    node.textContent = lines.shift() ?? (pending ? "Menunggu konfirmasi" : "—");
    for (const value of lines) detail(node, value);
    if (pending && (base != null || usdt != null)) detail(node, "Sebagian biaya menunggu konfirmasi");
  }

  function orderTable(orders, consistent) {
    const table = document.createElement("table");
    table.setAttribute("aria-label", "Rincian order dan fill posisi");
    const heading = table.createTHead().insertRow();
    for (const label of ["Waktu (WIB)", "Order", "Terisi (BTC)", "Harga rata-rata", "Biaya", "P&L terealisasi", "Alasan"]) {
      const th = document.createElement("th");
      th.scope = "col";
      th.textContent = label;
      heading.append(th);
    }
    const body = table.createTBody();
    if (!orders.length) cell(body.insertRow(), "Belum ada fill yang tercatat.", "table-empty").colSpan = 7;
    for (const order of orders) {
      const row = body.insertRow();
      const time = cell(row, date(order.filled_ms ?? order.created_ms));
      if (Number.isFinite(order.filled_ms)) detail(time, "Fill terakhir");
      else if (Number.isFinite(order.created_ms)) detail(time, "Order dibuat");
      const action = cell(row, order.side === "BUY" ? "Beli" : order.side === "SELL" ? "Jual" : "—");
      if (order.order_id) detail(action, `Order ${order.order_id}`);
      else if (order.client_id) detail(action, `ID bot ${order.client_id}`);
      const orderStatus = orderLabels[order.status] ?? "";
      detail(action, order.partial_fill && order.status !== "partial"
        ? [orderStatus, "Terisi sebagian"].filter(Boolean).join(" · ") : orderStatus);
      const executed = cell(row, amount(order.executed_btc, bitcoins, "BTC"), "number");
      if (order.partial_fill && order.quantity_btc != null) detail(executed, `Dipesan ${amount(order.quantity_btc, bitcoins, "BTC")}`);
      cell(row, amount(order.fill_price_usdt, prices, "USDT"), "number");
      fees(cell(row, "", "number"), order.fee_btc, order.fee_usdt, order.fee_status === "pending");
      cell(row, amount(consistent ? order.realized_pnl_usdt : null, pnl, "USDT"), "number");
      cell(row, order.reason || "—", "reason-cell");
    }
    return table;
  }

  function positionRows(position, index, consistent) {
    const key = String(position.position_id ?? position.opened_ms ?? index);
    const row = document.createElement("tr");
    const started = cell(row, date(position.opened_ms));
    if (position.opened_at_order_time) detail(started, "Order pembuka dibuat");
    if (Number.isFinite(position.closed_ms)) {
      const label = position.closed_at_order_time ? "Order penutup dibuat" : "Tutup";
      detail(started, `${label} ${date(position.closed_ms)}`);
    }
    if (Number.isFinite(position.carried_ms)) detail(started, `Diteruskan ${date(position.carried_ms)}`);
    const positionStatus = cell(row, positionLabels[position.status] ?? "—");
    if (numeric(position.carry_in_btc) > 0) detail(positionStatus, `Menerima sisa ${amount(position.carry_in_btc, bitcoins, "BTC")}`);
    const buy = cell(row, amount(position.bought_btc, bitcoins, "BTC"), "number");
    const sell = cell(row, amount(position.sold_btc, bitcoins, "BTC"), "number");
    if (position.average_buy_usdt != null) detail(buy, `Rata-rata ${amount(position.average_buy_usdt, prices, "USDT")}`);
    if (position.average_sell_usdt != null) detail(sell, `Rata-rata ${amount(position.average_sell_usdt, prices, "USDT")}`);
    cell(row, amount(position.remaining_btc, bitcoins, "BTC"), "number");
    fees(cell(row, "", "number"), position.fee_btc, position.fee_usdt, position.status === "fees_pending");
    cell(row, amount(consistent ? position.realized_pnl_usdt : null, pnl, "USDT"), "number");

    const more = document.createElement("tr");
    more.id = `live-journal-fills-${index}`;
    const details = more.insertCell();
    details.colSpan = 8;
    let built = false;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button";
    button.dataset.journalKey = key;
    button.setAttribute("aria-controls", more.id);
    function openDetails(open) {
      more.hidden = !open;
      button.textContent = open ? "Tutup fill" : "Lihat fill";
      button.setAttribute("aria-expanded", String(open));
      if (open && !built) {
        details.append(orderTable(position.orders ?? [], consistent));
        built = true;
      }
    }
    button.addEventListener("click", () => {
      const open = more.hidden;
      if (open) expanded.add(key);
      else expanded.delete(key);
      openDetails(open);
    });
    openDetails(expanded.has(key));
    row.insertCell().append(button);
    return [row, more];
  }

  function render(report) {
    const positions = Array.isArray(report.positions) ? report.positions : [];
    const consistent = report.consistent !== false;
    table.hidden = !positions.length;
    if (!consistent) status("Riwayat fill belum cocok dengan posisi yang tercatat. P&L jurnal belum tersedia.");
    else if (report.pending_orders?.length) status("Order pembuka baru masih menunggu fill.");
    else if (!positions.length) status("Belum ada posisi dengan fill yang tercatat.");
    else if (report.positions_count > positions.length) status(`Menampilkan ${positions.length} dari ${report.positions_count} posisi.`);
    else status("");
    const next = JSON.stringify([consistent, positions]);
    if (signature === next) return;
    signature = next;
    const focused = document.activeElement?.dataset.journalKey;
    positionsBody.replaceChildren(...positions.flatMap((position, index) => positionRows(position, index, consistent)));
    if (focused !== undefined) {
      const button = [...positionsBody.querySelectorAll("button")].find((node) => node.dataset.journalKey === focused);
      button?.focus({ preventScroll: true });
    }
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
    journal.setAttribute("aria-busy", "true");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      const response = await fetch("/api/trading/live/journal", { cache: "no-store", signal });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const report = await response.json();
      if (!controller.signal.aborted) render(report);
    } catch {
      if (!controller.signal.aborted) status(table.hidden ? "Jurnal posisi sementara tidak tersedia."
        : "Pembaruan gagal. Jurnal terakhir masih ditampilkan.", "error");
    } finally {
      if (request === controller) {
        request = null;
        refresh.disabled = false;
        journal.setAttribute("aria-busy", "false");
        if (active() && !controller.signal.aborted) timer = window.setTimeout(load, 60000);
      }
    }
  }

  function updateVisibility() {
    if (active()) load();
    else {
      window.clearTimeout(timer);
      request?.abort();
      request = null;
      refresh.disabled = false;
      journal.setAttribute("aria-busy", "false");
    }
  }

  refresh.addEventListener("click", load);
  btcReports.addEventListener("toggle", updateVisibility);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

(() => {
  "use strict";

  const panel = document.getElementById("live-trading-view");
  const btcReports = document.getElementById("trading-btc-reports");
  const field = (name) => document.getElementById(`live-reconciliation${name ? `-${name}` : ""}`);
  const refresh = field("refresh");
  const dateFormat = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const bitcoin = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 12 });
  const price = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const statusLabels = {
    healthy: ["Pemeriksaan selesai", "ready"],
    attention: ["Perlu ditinjau", "waiting"],
    unavailable: ["Data belum lengkap", "offline"],
  };
  const positionLabels = {
    flat: "Tidak ada posisi bot", managed: "Posisi bot tercatat", dust: "Di bawah minimum jual", unknown: "Belum dapat ditentukan",
  };
  const orderLabels = {
    pending: "Menunggu hasil", processing: "Diproses", new: "Diterima", partial: "Terisi sebagian",
    filled: "Terisi", rejected: "Ditolak", expired: "Kedaluwarsa", canceled: "Dibatalkan",
    closed_without_record: "Ditutup di bot",
  };
  const feeLabels = {
    confirmed: "Terkonfirmasi", pending: "Menunggu konfirmasi", unknown: "Belum diketahui",
    none: "—",
  };
  let request;
  let timer;

  function text(node, value) {
    if (node.textContent !== value) node.textContent = value;
  }

  function amount(value, formatter, unit) {
    if (value === null || value === undefined || value === "") return "—";
    const numeric = Number(value);
    return Number.isFinite(numeric) ? `${formatter.format(numeric)} ${unit}` : "—";
  }

  function date(value) {
    return Number.isFinite(value) ? dateFormat.format(value) : "—";
  }

  function age(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return "—";
    const whole = Math.floor(seconds);
    const minutes = Math.floor(whole / 60);
    if (minutes >= 1440) return `${Math.floor(minutes / 1440)} hari ${Math.floor(minutes % 1440 / 60)} jam`;
    if (minutes >= 60) return `${Math.floor(minutes / 60)} jam ${minutes % 60} mnt`;
    return minutes ? `${minutes} mnt ${whole % 60} dtk` : `${whole} dtk`;
  }

  function status(label, state, message = "") {
    const badge = field("status");
    badge.dataset.state = state;
    text(badge, label);
    text(field("message"), message);
  }

  function note(name, content) {
    const node = field(name);
    text(node, content);
    node.hidden = !content;
  }

  function cell(row, value, className = "") {
    const node = row.insertCell();
    node.className = className;
    node.textContent = value;
    return node;
  }

  function detail(node, value) {
    if (!value) return;
    const item = document.createElement("small");
    item.className = "execution";
    item.textContent = value;
    node.append(item);
  }

  function orders(items) {
    const body = field("orders");
    if (!items.length) {
      const row = document.createElement("tr");
      cell(row, "Belum ada catatan order bot.", "table-empty").colSpan = 6;
      body.replaceChildren(row);
      return;
    }
    body.replaceChildren(...items.map((order) => {
      const row = document.createElement("tr");
      cell(row, date(order.created_ms));
      const action = cell(row, order.side === "BUY" ? "Beli" : order.side === "SELL" ? "Jual" : "—");
      detail(action, order.order_id ? `Order ${order.order_id}` : order.client_id ? `ID bot ${order.client_id}` : "");
      const orderStatus = cell(row, orderLabels[order.status] ?? "Status belum tersedia");
      detail(orderStatus, "Tercatat di bot");
      detail(orderStatus, order.reason);
      if (order.exchange) {
        const exchange = order.exchange;
        const observed = Number.isFinite(exchange.observed_ms) ? ` · ${date(exchange.observed_ms)} WIB` : "";
        detail(orderStatus, `Tokocrypto · ${orderLabels[exchange.status] ?? "Status belum tersedia"}${observed}`);
      } else if (order.exchange_check === "not_found") {
        detail(orderStatus, "Tokocrypto belum menemukan order pada pemeriksaan ini.");
      } else if (order.exchange_check === "unavailable") {
        detail(orderStatus, "Status Tokocrypto belum dapat diperiksa.");
      }
      cell(row, age(order.age_seconds));
      const filled = cell(row, amount(order.executed_btc, bitcoin, "BTC"), "number");
      const fee = cell(row, feeLabels[order.fee_status] ?? "—");
      if (Number(order.fee_btc) > 0) detail(fee, amount(order.fee_btc, bitcoin, "BTC"));
      if (Number(order.fee_usdt) > 0) detail(fee, amount(order.fee_usdt, price, "USDT"));
      if (order.exchange?.executed_btc != null) detail(filled, `Tokocrypto · ${amount(order.exchange.executed_btc, bitcoin, "BTC")}`);
      if (order.exchange?.fee_status in feeLabels) detail(fee, `Tokocrypto · ${feeLabels[order.exchange.fee_status]}`);
      return row;
    }));
  }

  function findings(items) {
    const list = field("findings");
    list.replaceChildren(...items.filter((item) => item.message).map((item) => {
      const li = document.createElement("li");
      li.textContent = item.message;
      return li;
    }));
    list.hidden = !list.childElementCount;
  }

  function render(report) {
    const { account, ledger, position } = report;
    const [label, state] = statusLabels[report.status] ?? statusLabels.unavailable;
    status(label, state);
    field("report").hidden = false;
    text(field("free"), amount(account?.free_btc, bitcoin, "BTC"));
    text(field("locked"), amount(account?.locked_btc, bitcoin, "BTC"));
    text(field("total"), amount(account?.total_btc, bitcoin, "BTC"));
    text(field("position"), amount(ledger?.position_btc, bitcoin, "BTC"));
    text(field("position-status"), positionLabels[position?.status] ?? positionLabels.unknown);
    text(field("sellable"), amount(position?.sellable_btc, bitcoin, "BTC"));
    field("protective-position").hidden = position?.protective_btc == null;
    text(field("protective"), amount(position?.protective_btc, bitcoin, "BTC"));
    const observed = account?.observed_ms;
    note("checked", Number.isFinite(observed) ? `Saldo dari API baca diperbarui ${date(observed)} WIB.` : "");
    const rules = [];
    if (position?.min_btc != null) rules.push(`Minimum ${amount(position.min_btc, bitcoin, "BTC")}`);
    if (position?.min_notional_usdt != null) rules.push(`minimum nilai ${amount(position.min_notional_usdt, price, "USDT")}`);
    if (position?.bid_usdt != null) rules.push(`bid ${amount(position.bid_usdt, price, "USDT")}`);
    note("rules", rules.join(" · "));
    findings(report.findings ?? []);
    orders(report.orders ?? []);
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden" && btcReports?.open !== false;
  }

  async function load(verifyOrder = false) {
    if (!active() || request) return;
    window.clearTimeout(timer);
    const controller = new AbortController();
    request = controller;
    refresh.disabled = true;
    field("").setAttribute("aria-busy", "true");
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      const endpoint = "/api/trading/live/reconciliation";
      const response = await fetch(verifyOrder ? `${endpoint}?verify_order=true` : endpoint, { cache: "no-store", signal });
      if (response.status === 401 && !controller.signal.aborted) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const report = await response.json();
      if (!controller.signal.aborted) render(report);
    } catch {
      if (!controller.signal.aborted) {
        status("Pembaruan gagal", "offline", field("report").hidden
          ? "Rekonsiliasi sementara tidak tersedia."
          : "Data dari pemeriksaan terakhir masih ditampilkan.");
      }
    } finally {
      if (request === controller) {
        request = null;
        refresh.disabled = false;
        field("").setAttribute("aria-busy", "false");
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
      field("").setAttribute("aria-busy", "false");
    }
  }

  refresh.addEventListener("click", () => load(true));
  btcReports?.addEventListener("toggle", updateVisibility);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

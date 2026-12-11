(() => {
  "use strict";

  const endpoint = "/api/trading/live";
  const panel = document.getElementById("live-trading-view");
  const field = (name) => document.getElementById(`trading-${name}`);
  const form = field("settings");
  const cap = field("cap");
  const save = field("save");
  const activate = field("activate");
  const pause = field("pause");
  const confirm = field("confirm");
  const orderLabels = {
    pending: "Menunggu hasil",
    processing: "Diproses",
    new: "Diterima",
    partial: "Terisi sebagian",
    filled: "Terisi",
    rejected: "Ditolak",
    expired: "Kedaluwarsa",
    canceled: "Dibatalkan",
  };
  const wib = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
  let snapshot;
  let draftChanged = false;
  let saving = false;
  let confirmation;
  let refreshRequest;
  let timer;
  let ordersKey;

  function text(name, value) {
    const node = field(name);
    if (node.textContent !== value) node.textContent = value;
  }

  function date(value) {
    return Number.isFinite(value) ? wib.format(value) : "—";
  }

  function amount(value, unit) {
    if (value === null || value === undefined) return "—";
    const [whole, fraction] = String(value).split(".");
    const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ".");
    const decimals = fraction?.replace(/0+$/, "");
    const number = decimals ? `${grouped},${decimals}` : grouped;
    return unit === "%" ? `${number}%` : `${number} ${unit}`;
  }

  function showMessage(message, kind) {
    const flash = field("flash");
    flash.dataset.state = kind;
    text("flash", message);
    flash.hidden = !message;
  }

  function renderControls() {
    cap.disabled = !snapshot || saving;
    save.disabled = !snapshot || saving || !draftChanged;
    activate.hidden = snapshot?.enabled === true;
    activate.disabled = !snapshot || saving;
    pause.hidden = snapshot?.enabled !== true;
    pause.disabled = saving;
  }

  function addCell(row, value, alignRight = false) {
    const cell = row.insertCell();
    if (alignRight) cell.className = "number";
    cell.textContent = value;
    return cell;
  }

  function renderOrders(orders) {
    const key = JSON.stringify(orders);
    if (key === ordersKey) return;

    const body = field("orders");
    const rows = document.createDocumentFragment();
    if (orders.length === 0) {
      const row = document.createElement("tr");
      const empty = addCell(row, "Belum ada order riil.");
      empty.className = "table-empty";
      empty.colSpan = 7;
      rows.append(row);
    }

    for (const order of orders) {
      const row = document.createElement("tr");
      addCell(row, date(order.created_ms));
      const action = row.insertCell().appendChild(document.createElement("span"));
      action.className = "action";
      action.dataset.action = order.side;
      action.textContent = order.side === "BUY" ? "Beli" : "Jual";
      const status = addCell(row, orderLabels[order.status] || "Status belum tersedia");
      if (order.order_id) {
        const reference = document.createElement("small");
        reference.className = "execution";
        reference.textContent = `Order ${order.order_id}`;
        status.append(reference);
      }
      const fees = [
        [order.commission_base, "BTC"],
        [order.commission_quote, "USDT"],
      ].filter(([value]) => /[1-9]/.test(value ?? "")).map(([value, unit]) => amount(value, unit));
      addCell(row, amount(order.price, "USDT"), true);
      addCell(row, amount(order.executed_qty, "BTC"), true);
      addCell(row, amount(order.executed_quote, "USDT"), true);
      addCell(row, fees.join(" + ") || "—", true);
      rows.append(row);
    }
    body.replaceChildren(rows);
    ordersKey = key;
  }

  function render(data) {
    snapshot = data;
    if (!draftChanged) cap.value = data.order_limit_usdt.replace(".", ",");
    text("cap-note", `Batas tersimpan ${amount(data.order_limit_usdt, "USDT")} per pembelian, termasuk biaya.`);
    field("mode").dataset.state = data.enabled ? "ready" : "waiting";
    text("mode", data.enabled ? "Live diaktifkan" : "Live dijeda");
    text("worker-message", data.activity_message || "Menunggu status worker.");
    field("pending").hidden = !data.pending;
    field("daily-halt").hidden = !data.daily_halted;
    field("heartbeat").hidden = !data.heartbeat_ms;
    text("heartbeat", data.heartbeat_ms ? `Worker terakhir aktif ${date(data.heartbeat_ms)} WIB` : "");
    text("position", amount(data.position_btc, "BTC"));
    text("entry-cost", amount(data.entry_cost_usdt, "USDT"));
    text("realized", amount(data.realized_pnl_usdt, "USDT"));
    text("daily-loss", amount(data.max_daily_loss_usdt, "USDT"));
    text("stop-loss", amount(data.stop_loss_pct, "%"));
    renderOrders(data.orders);
    renderControls();
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  function scheduleRefresh() {
    window.clearTimeout(timer);
    if (active() && !saving) timer = window.setTimeout(refresh, 8000);
  }

  async function refresh() {
    if (!active() || saving || refreshRequest) return;
    const controller = new AbortController();
    refreshRequest = controller;
    try {
      const response = await fetch(endpoint, {
        cache: "no-store",
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Live API ${response.status}`);
      const data = await response.json();
      if (!controller.signal.aborted) render(data);
      if (field("flash").dataset.state === "connection") showMessage("", "");
    } catch {
      if (!controller.signal.aborted) showMessage("Status trading live sementara tidak tersedia.", "connection");
    } finally {
      refreshRequest = null;
      scheduleRefresh();
    }
  }

  function readCap() {
    const value = cap.value.trim().replace(",", ".");
    if (/^\d{1,8}(?:\.\d{1,8})?$/.test(value) && /[1-9]/.test(value)) return value;
    cap.setCustomValidity("Masukkan nominal positif yang valid, misalnya 8 atau 8,50.");
    cap.reportValidity();
    return null;
  }

  async function submitSettings(payload, success, keepDraft = false) {
    if (saving) return;
    saving = true;
    window.clearTimeout(timer);
    refreshRequest?.abort();
    renderControls();
    showMessage("Menyimpan pengaturan…", "saved");
    try {
      const response = await fetch(endpoint, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        cache: "no-store",
        signal: AbortSignal.timeout(12000),
      });
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      const data = await response.json().catch(() => null);
      if (response.status === 409) {
        showMessage("Pengaturan berubah di sesi lain. Periksa status terbaru sebelum menyimpan ulang.", "error");
        return;
      }
      if (!response.ok || !data) {
        showMessage(typeof data?.detail === "string" ? data.detail : "Pengaturan belum dapat disimpan.", "error");
        return;
      }
      if (!keepDraft) draftChanged = false;
      render(data);
      showMessage(success, "saved");
    } catch {
      showMessage("Status penyimpanan belum terkonfirmasi. Sedang memuat pengaturan terbaru.", "error");
    } finally {
      saving = false;
      renderControls();
      if (active()) {
        if (refreshRequest) scheduleRefresh();
        else refresh();
      }
    }
  }

  function updateVisibility() {
    if (active()) refresh();
    else {
      window.clearTimeout(timer);
      refreshRequest?.abort();
    }
  }

  cap.addEventListener("input", () => {
    cap.setCustomValidity("");
    draftChanged = cap.value.trim().replace(",", ".") !== snapshot?.order_limit_usdt;
    renderControls();
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!snapshot || saving) return;
    const value = readCap();
    if (value) submitSettings({ enabled: snapshot.enabled, order_limit_usdt: value, revision: snapshot.revision }, "Batas pembelian disimpan.");
  });
  activate.addEventListener("click", () => {
    if (!snapshot || snapshot.enabled || saving) return;
    const value = readCap();
    if (!value) return;
    confirmation = { enabled: true, order_limit_usdt: value, revision: snapshot.revision };
    text("confirm-detail", `Bot dapat mengirim order riil BTC/USDT dengan batas ${amount(value, "USDT")} per pembelian, termasuk biaya.`);
    confirm.returnValue = "";
    confirm.showModal();
  });
  confirm.addEventListener("close", () => {
    if (confirm.returnValue === "activate" && confirmation) submitSettings(confirmation, "Trading live diaktifkan.");
    confirmation = null;
  });
  pause.addEventListener("click", () => {
    if (snapshot?.enabled && !saving) {
      submitSettings({ enabled: false, order_limit_usdt: snapshot.order_limit_usdt, revision: snapshot.revision }, "Trading live dijeda.", true);
    }
  });
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

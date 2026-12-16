(() => {
  "use strict";

  const endpoint = "/api/trading/live";
  const panel = document.getElementById("live-trading-view");
  const field = (name) => document.getElementById(`trading-${name}`);
  const form = field("settings");
  const cap = field("cap");
  const lossCap = field("loss-cap");
  const buyCap = field("buy-cap");
  const inputs = [cap, lossCap, buyCap];
  const save = field("save");
  const reset = field("reset");
  const activate = field("activate");
  const pause = field("pause");
  const buyToggle = field("buy-toggle");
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
    closed_without_record: "Ditutup di bot",
  };
  const stopLabels = {
    waiting: "Menunggu posisi",
    paused: "Dijeda",
    watching: "Memantau harga",
    dust: "Di bawah minimum jual",
    blocked: "Pemeriksaan tertahan",
    triggered: "Harga pemicu tercapai",
    pending: "Menunggu konfirmasi order",
    cooldown: "Menunggu pemeriksaan ulang",
  };
  const wib = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
  const countFormat = new Intl.NumberFormat("id-ID");
  let snapshot;
  let draftRevision = null;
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

  function amount(value, unit, precision) {
    if (value === null || value === undefined) return "—";
    const [whole, fraction] = String(value).split(".");
    const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ".");
    const decimals = fraction?.slice(0, precision).replace(/0+$/, "");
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
    for (const input of inputs) input.disabled = !snapshot || saving;
    save.disabled = !snapshot || saving || draftRevision === null;
    reset.hidden = draftRevision === null;
    reset.disabled = saving;
    activate.hidden = snapshot?.enabled === true;
    activate.disabled = !snapshot || saving;
    pause.hidden = snapshot?.enabled !== true;
    pause.disabled = saving;
    buyToggle.hidden = snapshot?.enabled !== true;
    buyToggle.disabled = !snapshot || saving;
    text("buy-toggle", snapshot?.buy_paused ? "Lanjutkan BUY" : "Jeda BUY");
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
      if (order.order_id || order.status === "closed_without_record") {
        const reference = document.createElement("small");
        reference.className = "execution";
        reference.textContent = order.order_id
          ? `Order ${order.order_id}`
          : "Dua pemeriksaan Tokocrypto tidak menemukan order atau transaksi terkait.";
        status.append(reference);
      }
      if (order.stop_trigger_price != null) {
        const trigger = document.createElement("small");
        trigger.className = "execution";
        trigger.textContent = `Stop-loss intrakandle · pemicu ${amount(order.stop_trigger_price, "USDT", 2)}`;
        status.append(trigger);
      }
      const submission = [
        [order.submission_http_status, "HTTP"],
        [order.submission_exchange_code, "Kode Tokocrypto"],
      ].filter(([code]) => Number.isInteger(code)).map(([code, label]) => `${label} ${code}`);
      if (submission.length) {
        const diagnostic = document.createElement("small");
        diagnostic.className = "execution";
        if (order.submission_http_status === 200 && order.submission_exchange_code === 3703) {
          submission.unshift("Format ID order ditolak Tokocrypto");
        }
        diagnostic.textContent = submission.join(" · ");
        status.append(diagnostic);
      }
      const fees = [
        [order.commission_base, "BTC"],
        [order.commission_quote, "USDT"],
      ].filter(([value]) => /[1-9]/.test(value ?? "")).map(([value, unit]) => amount(value, unit));
      addCell(row, amount(order.price, "USDT"), true);
      addCell(row, amount(order.executed_qty, "BTC"), true);
      addCell(row, amount(order.executed_quote, "USDT"), true);
      addCell(row, order.fee_accounting_pending ? "Rekonsiliasi" : fees.join(" + ") || "—", true);
      rows.append(row);
    }
    body.replaceChildren(rows);
    ordersKey = key;
  }

  function renderStop(stop) {
    const mode = stop?.mode;
    field("intrabar-mode").dataset.state = mode === "active" ? "ready" : "waiting";
    text("intrabar-mode", mode === "active" ? "Mode eksekusi" : mode === "shadow" ? "Mode pantau" : "Menunggu worker");
    text("intrabar-status", stopLabels[stop?.status] || "Menunggu pemeriksaan");
    text("intrabar-message", stop?.message || "");
    text("intrabar-bid", amount(stop?.bid, "USDT", 2));
    text("intrabar-trigger", amount(stop?.trigger_price, "USDT", 2));
    text("intrabar-checked", date(stop?.checked_ms));
  }

  function render(data) {
    snapshot = data;
    if (draftRevision === null) {
      cap.value = data.order_limit_usdt.replace(".", ",");
      lossCap.value = data.max_daily_loss_usdt.replace(".", ",");
      buyCap.value = data.max_daily_buy_orders ?? "";
    }
    // Editing uses the stored general values. Readouts reflect the worker's tighter pilot ceilings.
    const limits = data.effective_limits ?? data;
    field("general-note").hidden = !limits.pilot;
    text("cap-note", limits.pilot
      ? `Batas efektif pilot ${amount(limits.order_limit_usdt, "USDT")}, termasuk biaya.`
      : `Batas tersimpan ${amount(data.order_limit_usdt, "USDT")}, termasuk biaya.`);
    field("mode").dataset.state = data.enabled ? "ready" : "waiting";
    text("mode", data.enabled ? "Live diaktifkan" : "Pengiriman order dijeda");
    field("buy-toggle-note").hidden = !data.enabled;
    field("buy-paused").hidden = !data.enabled || !data.buy_paused;
    text("worker-message", data.activity_message || "Menunggu status worker.");
    field("pending").hidden = !data.pending;
    field("daily-halt").hidden = !data.daily_halted;
    field("heartbeat").hidden = !data.heartbeat_ms;
    text("heartbeat", data.heartbeat_ms ? `Worker terakhir aktif ${date(data.heartbeat_ms)} WIB` : "");
    text("position", amount(data.position_btc, "BTC"));
    text("entry-cost", amount(data.entry_cost_usdt, "USDT"));
    text("realized", amount(data.realized_pnl_usdt, "USDT"));
    const realized = Number(data.realized_pnl_usdt);
    field("realized").dataset.pnl = realized > 0 ? "gain" : realized < 0 ? "loss" : "flat";
    text("daily-loss", amount(limits.max_daily_loss_usdt, "USDT"));
    const used = countFormat.format(data.daily_buy_orders);
    const limit = limits.max_daily_buy_orders == null ? "" : ` / ${countFormat.format(limits.max_daily_buy_orders)}`;
    text("daily-buys", `${used}${limit}`);
    text("stop-loss", amount(data.stop_loss_pct, "%"));
    renderStop(data.intrabar_stop);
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

  function decimalText(input) {
    return input.value.trim().replace(",", ".");
  }

  function comparableAmount(value) {
    const [whole, fraction] = value.split(".");
    const digits = whole.replace(/^0+(?=\d)/, "");
    const decimals = fraction?.replace(/0+$/, "");
    return decimals ? `${digits}.${decimals}` : digits;
  }

  function readPositiveAmount(input) {
    const value = decimalText(input);
    if (/^\d{1,8}(?:\.\d{1,8})?$/.test(value) && /[1-9]/.test(value)) return value;
    input.setCustomValidity("Masukkan nominal positif yang valid, misalnya 8 atau 8,50.");
    input.reportValidity();
    return null;
  }

  function settingsFromForm(enabled) {
    const orderLimit = readPositiveAmount(cap);
    if (orderLimit === null) return null;
    const lossLimit = readPositiveAmount(lossCap);
    if (lossLimit === null) return null;
    const countLimit = buyCap.value.trim();
    if (countLimit && !/^\d{1,8}$/.test(countLimit)) {
      buyCap.setCustomValidity("Masukkan jumlah pembelian bulat mulai dari 0, atau kosongkan.");
      buyCap.reportValidity();
      return null;
    }
    if (draftRevision !== null && draftRevision !== snapshot.revision) {
      showMessage("Pengaturan berubah di sesi lain. Batalkan perubahan untuk memuat nilai terbaru.", "error");
      return null;
    }
    const payload = { enabled, revision: snapshot.revision, order_limit_usdt: orderLimit };
    if (comparableAmount(lossLimit) !== comparableAmount(snapshot.max_daily_loss_usdt)) {
      payload.max_daily_loss_usdt = lossLimit;
    }
    const maxBuys = countLimit ? Number(countLimit) : null;
    if (maxBuys !== snapshot.max_daily_buy_orders) payload.max_daily_buy_orders = maxBuys;
    return payload;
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
      if (!keepDraft) draftRevision = null;
      else if (draftRevision === payload.revision) draftRevision = data.revision;
      render(data);
      showMessage(success, "saved");
      panel.dispatchEvent(new Event("live:settings-saved"));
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

  for (const input of inputs) input.addEventListener("input", () => {
    input.setCustomValidity("");
    if (!snapshot) return;
    const changed = comparableAmount(decimalText(cap)) !== comparableAmount(snapshot.order_limit_usdt)
      || comparableAmount(decimalText(lossCap)) !== comparableAmount(snapshot.max_daily_loss_usdt)
      || buyCap.value.trim() !== String(snapshot.max_daily_buy_orders ?? "");
    draftRevision = changed ? (draftRevision ?? snapshot.revision) : null;
    renderControls();
  });
  reset.addEventListener("click", () => {
    if (!snapshot || saving) return;
    draftRevision = null;
    for (const input of inputs) input.setCustomValidity("");
    render(snapshot);
    showMessage("", "");
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!snapshot || saving) return;
    const settings = settingsFromForm(snapshot.enabled);
    if (settings) submitSettings(settings, "Pengaturan live disimpan.");
  });
  activate.addEventListener("click", () => {
    if (!snapshot || snapshot.enabled || saving) return;
    confirmation = settingsFromForm(true);
    if (!confirmation) return;
    const purchase = amount(confirmation.order_limit_usdt, "USDT");
    const loss = amount(confirmation.max_daily_loss_usdt ?? snapshot.max_daily_loss_usdt, "USDT");
    const number = Object.hasOwn(confirmation, "max_daily_buy_orders") ? confirmation.max_daily_buy_orders : snapshot.max_daily_buy_orders;
    const count = number === null ? "tanpa batas jumlah pembelian" : `maksimal ${countFormat.format(number)} pembelian per hari`;
    const buyNote = snapshot.buy_paused ? " BUY masih dijeda." : "";
    const pilotNote = snapshot.effective_limits?.pilot ? " Batas pilot yang lebih rendah tetap berlaku." : "";
    text("confirm-detail", `Batas umum order riil BTC/USDT sebesar ${purchase} per pembelian termasuk biaya, batas rugi ${loss} per hari, dan ${count}.${pilotNote}${buyNote}`);
    confirm.returnValue = "";
    confirm.showModal();
  });
  confirm.addEventListener("close", () => {
    if (confirm.returnValue === "activate" && confirmation) submitSettings(confirmation, "Trading live diaktifkan.");
    confirmation = null;
  });
  pause.addEventListener("click", () => {
    if (snapshot?.enabled && !saving) {
      submitSettings({ enabled: false, order_limit_usdt: snapshot.order_limit_usdt, revision: snapshot.revision }, "Semua order baru dijeda.", true);
    }
  });
  buyToggle.addEventListener("click", () => {
    if (!snapshot?.enabled || saving) return;
    const buyPaused = !snapshot.buy_paused;
    submitSettings({
      enabled: true, order_limit_usdt: snapshot.order_limit_usdt, revision: snapshot.revision, buy_paused: buyPaused,
    }, buyPaused ? "BUY dijeda. Proteksi SELL tetap berjalan." : "Jeda BUY dilepas. Pembelian mengikuti pengaturan risiko.", true);
  });
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

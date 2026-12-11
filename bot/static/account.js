(() => {
  "use strict";

  const byId = (id) => document.getElementById(id);
  const panel = byId("account-view");
  const refreshButton = byId("account-refresh");
  const status = byId("account-status");
  const message = byId("account-message");
  const updatedAt = byId("account-updated-at");
  const balanceTable = byId("account-balances-table");
  const balanceRows = byId("account-balances");
  const empty = byId("account-empty");
  const formatDateTime = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta",
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
  let lastStatus;
  let loading = false;

  function setStatus(state, label, detail = "") {
    status.dataset.state = state;
    status.textContent = label;
    message.textContent = detail;
  }

  function formatAmount(value) {
    const [whole, fraction] = value.split(".");
    const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ".");
    const decimals = fraction?.replace(/0+$/, "");
    return decimals ? `${grouped},${decimals}` : grouped;
  }

  function renderAccount(data) {
    if (data.status === "not_configured") {
      setStatus("not_configured", "Belum dikonfigurasi", data.message || "API key Tokocrypto perlu disiapkan di server.");
      updatedAt.textContent = "—";
      balanceRows.replaceChildren();
      balanceTable.hidden = true;
      empty.textContent = "Saldo belum tersedia.";
      empty.hidden = false;
      return;
    }
    if (data.status !== "connected") throw new Error("Unexpected account status");

    const time = formatDateTime.format(new Date(data.updated_at));
    const rows = document.createDocumentFragment();
    for (const { asset, free, locked } of data.balances) {
      const row = document.createElement("tr");
      const name = document.createElement("th");
      name.scope = "row";
      name.textContent = asset;
      const available = document.createElement("td");
      available.className = "number";
      available.textContent = formatAmount(free);
      const reserved = document.createElement("td");
      reserved.className = "number";
      reserved.textContent = formatAmount(locked);
      row.append(name, available, reserved);
      rows.append(row);
    }
    balanceRows.replaceChildren(rows);
    balanceTable.hidden = data.balances.length === 0;
    empty.textContent = "Tidak ada aset dengan saldo.";
    empty.hidden = data.balances.length > 0;
    updatedAt.textContent = time;
    setStatus("connected", "Terhubung");
  }

  function showError(detail = "Gagal memuat saldo. Coba segarkan.") {
    if (lastStatus === "connected") {
      detail += " Data dari pembaruan terakhir masih tampil.";
    } else {
      empty.textContent = "Saldo belum tersedia.";
    }
    setStatus("error", "Koneksi bermasalah", detail);
  }

  async function loadAccount() {
    if (loading) return;
    loading = true;
    refreshButton.disabled = true;
    panel.setAttribute("aria-busy", "true");
    setStatus("loading", "Memeriksa koneksi…");
    try {
      const response = await fetch("/api/tokocrypto/account", {
        cache: "no-store",
        signal: AbortSignal.timeout(30000),
      });
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) {
        const body = response.status === 424 ? await response.json().catch(() => null) : null;
        showError(typeof body?.detail === "string" ? body.detail : undefined);
        return;
      }
      const data = await response.json();
      renderAccount(data);
      lastStatus = data.status;
    } catch {
      showError();
    } finally {
      loading = false;
      refreshButton.disabled = false;
      panel.setAttribute("aria-busy", "false");
    }
  }

  function loadOnActivation() {
    if (!lastStatus) loadAccount();
  }

  panel.addEventListener("dashboard:tab-activated", loadOnActivation);
  refreshButton.addEventListener("click", loadAccount);
  if (!panel.hidden) loadOnActivation();
})();

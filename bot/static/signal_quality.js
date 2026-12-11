(() => {
  "use strict";

  const byId = (id) => document.getElementById(id);
  const panel = byId("evaluation-view");
  const refreshButton = byId("signal-quality-refresh");
  const exportButton = byId("signal-quality-export");
  const filter = byId("signal-quality-filter");
  const horizons = [1, 3, 6];
  const states = { pending: "Menunggu", gap: "Candle terputus", unavailable: "Data tidak tersedia" };
  const numberFormat = new Intl.NumberFormat("id-ID");
  const percentFormat = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 2, signDisplay: "exceptZero" });
  const localDate = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
  let data;
  let request;
  let timer;

  function date(value) {
    return Number.isFinite(value) ? localDate.format(value) : "—";
  }

  function setStatus(message, state = "") {
    const node = byId("signal-quality-status");
    node.textContent = message;
    node.dataset.state = state;
    node.hidden = !message;
  }

  function cell(row, value, numeric = false) {
    const node = row.insertCell();
    node.textContent = value;
    if (numeric) node.className = "number";
    return node;
  }

  function percent(value) {
    return value === null || value === undefined ? "—" : `${percentFormat.format(Number(value))}%`;
  }

  function selectedRows() {
    return data.signals.filter((row) => !filter.value || row.signal === filter.value);
  }

  function renderRows() {
    if (!data) return;
    const entries = selectedRows();
    const fragment = document.createDocumentFragment();
    if (!entries.length) {
      const node = cell(fragment.appendChild(document.createElement("tr")), "Belum ada sinyal untuk ditampilkan.");
      node.colSpan = 7;
      node.className = "table-empty";
    }
    for (const entry of entries) {
      const row = fragment.appendChild(document.createElement("tr"));
      cell(row, date(entry.candle_close));
      const badge = row.insertCell().appendChild(document.createElement("span"));
      badge.className = "action";
      badge.dataset.action = entry.signal;
      badge.textContent = entry.signal;
      cell(row, entry.paper_action || "—");
      const live = cell(row, entry.live_action || "—");
      if (entry.live_reason) {
        const detail = document.createElement("small");
        detail.className = "subtle signal-result-detail";
        detail.textContent = entry.live_reason;
        live.append(detail);
      }
      for (const horizon of horizons) {
        const outcome = entry.outcomes[horizon];
        cell(row, outcome?.status === "measured" ? percent(outcome.return_pct) : states[outcome?.status] ?? "—", true);
      }
    }
    byId("signal-quality-rows").replaceChildren(fragment);
    exportButton.disabled = !entries.length;
  }

  function render(payload) {
    data = payload;
    for (const side of ["BUY", "SELL"]) {
      for (const horizon of horizons) {
        const stats = data.stats[side][horizon];
        byId(`signal-${side.toLowerCase()}-${horizon}`).textContent = stats.samples
          ? `${percent(stats.average_return_pct)} · ${numberFormat.format(stats.favorable)}/${numberFormat.format(stats.samples)} positif`
          : "Belum ada hasil";
      }
    }
    const window = data.window_start_ms === null
      ? "Menunggu riwayat candle."
      : `${data.symbol} · ${data.interval} · ${date(data.window_start_ms)} – ${date(data.window_end_ms)} WIB · ${numberFormat.format(data.signal_count)} sinyal`;
    const detail = data.signals.length < data.signal_count ? ` · ${numberFormat.format(data.signals.length)} sinyal terakhir di tabel` : "";
    byId("signal-quality-window").textContent = window + detail;
    byId("signal-quality-report").hidden = false;
    renderRows();
    setStatus(data.live_history_available ? "" : "Riwayat live belum tersedia. Hasil pergerakan harga tetap ditampilkan.");
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  async function load() {
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    window.clearTimeout(timer);
    refreshButton.disabled = true;
    if (!data) setStatus("Memuat kualitas sinyal…");
    try {
      const response = await fetch("/api/evaluation/signals", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Signal report ${response.status}`);
      const payload = await response.json();
      if (!controller.signal.aborted) render(payload);
    } catch {
      if (!controller.signal.aborted) setStatus("Laporan sinyal sementara tidak tersedia. Coba segarkan.", "error");
    } finally {
      request = null;
      refreshButton.disabled = false;
      if (active()) timer = window.setTimeout(load, controller.signal.aborted && !data ? 0 : 60000);
    }
  }

  function csvCell(value) {
    let text = String(value ?? "");
    const decimal = /^-?\d+(?:\.\d+)?$/.test(text);
    if (!decimal && /^[\s]*[=+@-]/.test(text)) text = `'${text}`;
    return `"${text.replace(/"/g, '""')}"`;
  }

  function download() {
    if (!data) return;
    const columns = ["Candle (WIB)", "Pasangan", "Interval", "Sinyal", "Harga referensi", "Aksi paper", "Alasan paper", "Aksi live", "Alasan live"];
    for (const horizon of horizons) columns.push(`Hasil ${horizon} candle (%)`, `Status ${horizon} candle`);
    const dataRows = selectedRows().map((entry) => {
      const row = [date(entry.candle_close), data.symbol, data.interval, entry.signal, entry.reference_price,
        entry.paper_action, entry.paper_reason, entry.live_action, entry.live_reason];
      for (const horizon of horizons) {
        const outcome = entry.outcomes[horizon];
        row.push(outcome?.return_pct, outcome?.status);
      }
      return row;
    });
    const csv = [columns, ...dataRows].map((line) => line.map(csvCell).join(",")).join("\r\n");
    const url = URL.createObjectURL(new Blob(["\uFEFF", csv], { type: "text/csv;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = "bot-analysis-kualitas-sinyal.csv";
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function updateVisibility() {
    if (active()) load();
    else {
      window.clearTimeout(timer);
      request?.abort();
    }
  }

  filter.addEventListener("change", renderRows);
  exportButton.addEventListener("click", download);
  refreshButton.addEventListener("click", load);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

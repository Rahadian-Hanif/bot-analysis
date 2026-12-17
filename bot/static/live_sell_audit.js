(() => {
  "use strict";

  const panel = document.getElementById("live-trading-view");
  const btcReports = document.getElementById("trading-btc-reports");
  const section = document.getElementById("live-sell-audit");
  const field = (name) => document.getElementById(`live-sell-audit-${name}`);
  const refresh = field("refresh");
  const message = field("message");
  const reportContent = field("report");
  const dates = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const pnl = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8, signDisplay: "exceptZero" });
  const counts = new Intl.NumberFormat("id-ID");
  const price = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const btc = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 12 });
  const positions = field("positions");
  const workerLabels = {
    idle: "Menunggu posisi BTC yang dapat dijual.",
    dust: "Sisa posisi BTC di bawah minimum jual.",
    settling: "Menunggu rekonsiliasi posisi atau order.",
    sampling: "Pengamatan bid dan volume posisi BTC berjalan.",
    quote_unavailable: "Kutipan bid dan volume sementara tidak tersedia.",
    stale: "Pengamatan kutipan terlambat.",
  };
  const coverageLabels = {
    none: "Belum ada data bid dan volume",
    partial: "Cakupan parsial",
    sampled: "Kutipan terekam",
  };
  let request;
  let timer;

  function amount(value, formatter, unit = "") {
    if (value == null || value === "") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? formatter.format(number) + unit : "—";
  }

  function date(value) {
    return Number.isFinite(value) ? dates.format(value) : "—";
  }

  function status(text, state = "") {
    if (message.textContent !== text) message.textContent = text;
    message.dataset.state = state;
    message.hidden = !text;
  }

  function cell(row, text, className = "number") {
    const node = row.insertCell();
    node.className = className;
    node.textContent = text;
    return node;
  }

  function detail(node, text) {
    const note = document.createElement("small");
    note.className = "execution";
    note.textContent = text;
    node.append(note);
  }

  function positionRow(position) {
    const row = document.createElement("tr");
    const time = cell(row, date(position.opened_ms), "");
    if (position.status === "open") detail(time, "Masih terbuka");
    else if (Number.isFinite(position.sell_ms)) detail(time, `SELL ${date(position.sell_ms)}`);
    else if (Number.isFinite(position.sell_order_ms)) detail(time, `Order SELL dibuat ${date(position.sell_order_ms)}`);
    if (position.quantity_btc != null) detail(time, amount(position.quantity_btc, btc, " BTC"));

    const peak = cell(row, amount(position.best_net_usdt, pnl, " USDT"));
    if (Number.isFinite(position.best_observed_ms)) detail(peak, date(position.best_observed_ms));
    if (position.best_bid_usdt != null) detail(peak, `Bid ${amount(position.best_bid_usdt, price, " USDT")}`);
    if (position.best_bid_quantity_btc != null) {
      detail(peak, `Volume ${amount(position.best_bid_quantity_btc, btc, " BTC")}`);
    }
    const realized = cell(row, amount(position.actual_realized_usdt, pnl, " USDT"));
    if (position.reason) detail(realized, position.reason);
    cell(row, amount(position.delta_usdt, pnl, " USDT"));

    const coverage = cell(row, coverageLabels[position.coverage] ?? "—", "");
    if (position.sample_count > 0) {
      detail(coverage, `${amount(position.executable_count, counts)}/${amount(position.sample_count, counts)} kutipan memenuhi syarat jual`);
      const first = position.first_observed_ms;
      const last = position.last_observed_ms;
      if (Number.isFinite(first) && Number.isFinite(last)) {
        detail(coverage, first === last ? date(first) : `${date(first)} – ${date(last)}`);
      }
    }
    return row;
  }

  function render(report) {
    if (report == null) {
      reportContent.hidden = true;
      status("Pengamatan bid dan volume BTC belum dimulai.");
      return;
    }
    if (!report.ledger_consistent) {
      reportContent.hidden = true;
      status("Menunggu kecocokan riwayat fill dengan buku bot.");
      return;
    }
    const rows = report.rows ?? [];
    if (!rows.length) {
      reportContent.hidden = true;
      status(workerLabels[report.status] ?? "Belum ada posisi BTC untuk diaudit.");
      return;
    }

    status(workerLabels[report.status] ?? "");
    const summary = report.summary;
    const notes = [];
    if (Number.isFinite(report.started_ms)) notes.push(`Pengamatan dimulai ${date(report.started_ms)} WIB.`);
    if (Number.isFinite(report.poll_seconds)) notes.push(`Interval pengamatan ${amount(report.poll_seconds, counts, " detik")}.`);
    if (Number.isFinite(report.last_quote_ms)) notes.push(`Kutipan terbaru ${date(report.last_quote_ms)} WIB.`);
    if (summary?.settled_sells > 0) {
      notes.push(`${amount(summary.audited_sells, counts)} dari ${amount(summary.settled_sells, counts)} SELL memiliki puncak yang bisa dihitung.`);
    }
    const coverage = field("coverage");
    coverage.textContent = notes.join(" ");
    coverage.hidden = !coverage.textContent;
    positions.replaceChildren(...rows.map(positionRow));
    reportContent.hidden = false;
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
      const response = await fetch("/api/trading/live/sell-timing", { cache: "no-store", signal });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const report = await response.json();
      if (!controller.signal.aborted) render(report);
    } catch {
      if (!controller.signal.aborted) status(reportContent.hidden ? "Audit waktu jual sementara tidak tersedia."
        : "Pembaruan gagal. Laporan terakhir masih ditampilkan.", "error");
    } finally {
      if (request === controller) {
        request = null;
        refresh.disabled = false;
        section.setAttribute("aria-busy", "false");
        if (active() && !controller.signal.aborted) timer = window.setTimeout(load, 60000);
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

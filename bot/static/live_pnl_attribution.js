(() => {
  "use strict";

  const panel = document.getElementById("live-trading-view");
  const btcReports = document.getElementById("trading-btc-reports");
  const section = document.getElementById("live-pnl-attribution");
  const field = (name) => document.getElementById(`live-pnl-attribution-${name}`);
  const refresh = field("refresh");
  const message = field("message");
  const reportContent = field("report");
  const coverage = field("coverage");
  const table = field("table");
  const salesBody = field("sales");
  const dates = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
  const btc = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 12 });
  const usdt = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8 });
  const price = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const pnl = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8, signDisplay: "exceptZero" });
  const bps = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const rate = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 2 });
  const counts = new Intl.NumberFormat("id-ID");
  let request;
  let timer;

  function numeric(value) {
    if (value == null || value === "") return null;
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }

  function amount(value, formatter, unit) {
    const number = numeric(value);
    return number === null ? "—" : `${formatter.format(number)} ${unit}`;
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

  function saleRow(sale) {
    const row = document.createElement("tr");
    const when = sale.filled_ms ?? sale.created_ms;
    const time = cell(row, Number.isFinite(when) ? dates.format(when) : "—", "");
    if (Number.isFinite(when)) detail(time, sale.filled_ms == null ? "Order dibuat" : "Fill terakhir");
    if (sale.order_id != null) detail(time, `Order ${sale.order_id}`);
    cell(row, amount(sale.quantity_btc, btc, "BTC"));

    const prices = cell(row, `BUY ${amount(sale.average_buy_usdt, price, "USDT")}`);
    detail(prices, `SELL ${amount(sale.average_sell_usdt, price, "USDT")}`);
    const spread = cell(row, amount(sale.entry_spread_bps, bps, "bps"));
    const spreadCoverage = numeric(sale.entry_spread_coverage_pct);
    if (sale.entry_spread_bps != null && spreadCoverage !== null && spreadCoverage < 100) {
      detail(spread, `Cakupan ${rate.format(spreadCoverage)}% dari BTC yang dialokasikan`);
    }

    cell(row, amount(sale.gross_pnl_usdt, pnl, "USDT"));
    const fees = cell(row, `BUY ${amount(sale.entry_fees_usdt, usdt, "USDT")}`);
    detail(fees, `SELL ${amount(sale.exit_fees_usdt, usdt, "USDT")}`);
    cell(row, amount(sale.net_pnl_usdt, pnl, "USDT"));
    cell(row, sale.reason || "—", "reason-cell");
    return row;
  }

  function render(report) {
    if (!report.consistent) {
      reportContent.hidden = true;
      status("Riwayat fill belum cocok dengan buku bot. Analisis laba dan rugi belum tersedia.");
      return;
    }

    const summary = report.summary;
    const pending = numeric(report.pending_fee_sells) ?? 0;
    if (!summary.sell_count) {
      reportContent.hidden = true;
      status(pending ? "Biaya SELL masih menunggu konfirmasi." : "Belum ada SELL yang sudah dibukukan.");
      return;
    }

    status(pending ? `${counts.format(pending)} order SELL masih menunggu konfirmasi biaya.` : "");
    field("gross").textContent = amount(summary.gross_pnl_usdt, pnl, "USDT");
    field("entry-fees").textContent = amount(summary.entry_fees_usdt, usdt, "USDT");
    field("exit-fees").textContent = amount(summary.exit_fees_usdt, usdt, "USDT");
    field("net").textContent = amount(summary.net_pnl_usdt, pnl, "USDT");

    const sales = report.sells ?? [];
    const count = summary.sell_count;
    const feeLosses = summary.profit_before_fees_loss_after_count;
    const scope = sales.length < count ? `Ringkasan ${counts.format(count)} SELL, dengan ${counts.format(sales.length)} order terakhir ditampilkan.`
      : `${counts.format(count)} SELL sudah dibukukan.`;
    coverage.textContent = feeLosses > 0 ? `${scope} ${counts.format(feeLosses)} beralih dari laba menjadi rugi setelah biaya.` : scope;
    coverage.hidden = false;
    salesBody.replaceChildren(...sales.map(saleRow));
    table.hidden = !sales.length;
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
      const response = await fetch("/api/trading/live/pnl-attribution", { cache: "no-store", signal });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const report = await response.json();
      if (!controller.signal.aborted) render(report);
    } catch {
      if (!controller.signal.aborted) status(reportContent.hidden ? "Laporan sementara tidak tersedia."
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

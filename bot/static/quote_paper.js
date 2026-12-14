(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("quote-paper");
  const field = (name) => document.getElementById(`quote-paper-${name}`);
  const refresh = field("refresh");
  const count = new Intl.NumberFormat("id-ID");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const dateOptions = {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  };
  const time = new Intl.DateTimeFormat("id-ID", dateOptions);
  const quoteTime = new Intl.DateTimeFormat("id-ID", { ...dateOptions, second: "2-digit" });
  const statuses = {
    waiting: "Menunggu kutipan pertama dalam periode uji.",
    running: "Uji paper berjalan. Hasil masih sementara.",
    complete: "Uji paper selesai.",
  };
  const periodStatuses = {
    waiting: "Menunggu data",
    running: "Berjalan",
    stale: "Kutipan terlambat",
    complete: "Selesai",
    incomplete: "Selesai dengan cakupan parsial",
    no_data: "Tanpa kutipan",
  };
  let request;
  let timer;
  let complete = false;

  function format(value, formatter, suffix = "") {
    if (value == null || value === "") return "—";
    const parsed = Number(value);
    return Number.isFinite(parsed) ? `${formatter.format(parsed)}${suffix}` : "—";
  }

  function date(timestamp, formatter = time) {
    return Number.isFinite(timestamp) ? formatter.format(timestamp) : "—";
  }

  function status(message, state = "") {
    const node = field("status");
    node.textContent = message;
    node.dataset.state = state;
    node.hidden = !message;
  }

  function note(cell, value) {
    const detail = document.createElement("small");
    detail.className = "subtle";
    detail.textContent = value;
    cell.append(detail);
  }

  function strategy(row, result) {
    const cell = row.insertCell();
    cell.className = "number";
    cell.textContent = format(result?.net_usdt, signed, " USDT");
    if (!result) return;
    note(cell, `Realisasi ${format(result.realized_usdt, signed, " USDT")}`);
    note(cell, `Drawdown ${format(result.drawdown_pct, amount, "%")}`);
    note(cell, `${format(result.completed_trades, count)} transaksi selesai`);
  }

  function periodRow(period) {
    const row = document.createElement("tr");
    const heading = document.createElement("th");
    heading.scope = "row";
    heading.textContent = `${date(period.starts_ms)} – ${date(period.ends_ms)}`;
    if (periodStatuses[period.status]) note(heading, periodStatuses[period.status]);
    row.append(heading);
    strategy(row, period.arms?.baseline);
    strategy(row, period.arms?.candidate);

    const coverage = row.insertCell();
    coverage.textContent = "—";
    if (period.last_observed_ms != null) {
      coverage.textContent = `${format(period.quote_samples, count)} kutipan · ${format(period.buy_signals, count)} sinyal BUY`;
      note(coverage, `${format(period.filtered_buys, count)} ditolak penyaring · ${format(period.unscored_buys, count)} tanpa skor`);
      note(coverage, `Hingga ${date(period.last_observed_ms, quoteTime)} WIB`);
    }
    return row;
  }

  function render(report) {
    complete = report?.status === "complete";
    field("report").hidden = !report;
    if (!report) {
      status("Laporan uji paper BTC dengan bid/ask belum tersedia.");
      return;
    }

    status(statuses[report.status] ?? "Status uji paper sementara tidak tersedia.");
    field("period").textContent = `${date(report.started_ms)} – ${date(report.ends_ms)}`;
    const fee = report.fee_bps == null ? "—" : format(Number(report.fee_bps) / 100, amount, "%/sisi");
    field("costs").textContent = `${format(report.order_limit_usdt, amount, " USDT")} · Fee ${fee}`;
    field("observed").textContent = date(report.last_observed_ms, quoteTime);
    field("book").textContent = report.last_bid == null || report.last_ask == null ? "—"
      : `${format(report.last_bid, amount)} / ${format(report.last_ask, amount, " USDT")}`;
    field("rule").textContent = `Penyaring mensyaratkan estimasi laba bersih positif dan peluang impas minimal ${format(report.min_breakeven_pct, amount, "%")} dari ${format(report.neighbors, count)} pembanding.`;
    field("rows").replaceChildren(...(report.periods ?? []).map(periodRow));
    const detail = field("note");
    detail.hidden = false;
    detail.textContent = `Kutipan disampel tiap ${format(report.quote_interval_seconds, count, " detik")}. Kedua simulasi memakai stop-loss ${format(report.stop_loss_pct, amount, "%")} dan batas rugi harian ${format(report.max_daily_loss_usdt, amount, " USDT")}. Posisi terbuka dinilai pada bid terakhir setelah biaya jual.`;
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  async function load() {
    window.clearTimeout(timer);
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    refresh.disabled = true;
    section.setAttribute("aria-busy", "true");
    if (field("report").hidden) status("Memuat hasil uji paper BTC dengan bid/ask…");
    try {
      const response = await fetch("/api/research/quote-paper", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Quote paper report ${response.status}`);
      const payload = await response.json();
      if (!controller.signal.aborted) render(payload.report);
    } catch {
      if (!controller.signal.aborted) {
        const message = field("report").hidden ? "Laporan sementara tidak tersedia. Coba segarkan."
          : "Pembaruan gagal. Hasil terakhir masih tampil.";
        status(message, "error");
      }
    } finally {
      request = null;
      refresh.disabled = false;
      section.setAttribute("aria-busy", "false");
      if (active() && !complete) timer = window.setTimeout(load, controller.signal.aborted ? 0 : 60000);
    }
  }

  function updateVisibility() {
    if (active()) load();
    else {
      window.clearTimeout(timer);
      request?.abort();
    }
  }

  refresh.addEventListener("click", load);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

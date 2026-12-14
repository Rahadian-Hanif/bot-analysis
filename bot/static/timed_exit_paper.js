(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("timed-exit-paper");
  const field = (name) => document.getElementById(`timed-exit-paper-${name}`);
  const refresh = field("refresh");
  const count = new Intl.NumberFormat("id-ID");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const dateOptions = {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  };
  const dateTime = new Intl.DateTimeFormat("id-ID", dateOptions);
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

  function format(value, formatter, unit = "") {
    if (value == null || value === "") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? formatter.format(number) + unit : "—";
  }

  function date(timestamp, formatter = dateTime) {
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

  function renderArm(row, arm, periodStatus, timed = false) {
    const cell = row.insertCell();
    cell.className = "number";
    cell.textContent = format(arm?.net_usdt, signed, " USDT");
    if (!arm) return;
    note(cell, `Realisasi ${format(arm.realized_usdt, signed, " USDT")}`);
    note(cell, `Drawdown ${format(arm.drawdown_pct, amount, "%")}`);
    note(cell, `${format(arm.completed_trades, count)} transaksi selesai`);
    if (!timed) return;
    note(cell, `${format(arm.time_exits, count)} SELL karena waktu`);
    if (arm.time_checks_missed > 0) {
      note(cell, `${format(arm.time_checks_missed, count)} pemeriksaan waktu terlewat`);
    }
    const compared = arm.comparison;
    if (compared && arm.time_exits > 0) {
      note(cell, `Pembanding ${format(compared.baseline_profitable, count)} untung · ${format(compared.baseline_loss, count)} rugi · ${format(compared.baseline_breakeven, count)} impas`);
      if (compared.pending > 0) {
        const ended = periodStatus === "complete" || periodStatus === "incomplete";
        const label = ended ? "baseline belum SELL saat periode berakhir" : "pembanding belum selesai";
        note(cell, `${format(compared.pending, count)} ${label}`);
      }
      if (compared.unmatched > 0) {
        note(cell, `${format(compared.unmatched, count)} tanpa SELL pembanding yang lebih lambat`);
      }
    }
  }

  function periodRow(period) {
    const row = document.createElement("tr");
    const heading = document.createElement("th");
    heading.scope = "row";
    heading.textContent = `${date(period.starts_ms)} – ${date(period.ends_ms)}`;
    if (periodStatuses[period.status]) note(heading, periodStatuses[period.status]);
    row.append(heading);
    renderArm(row, period.arms?.baseline, period.status);
    renderArm(row, period.arms?.time_45, period.status, true);
    renderArm(row, period.arms?.time_90, period.status, true);
    const coverage = row.insertCell();
    coverage.textContent = "—";
    if (period.last_observed_ms != null) {
      coverage.textContent = `${format(period.quote_samples, count)} kutipan · ${format(period.buy_signals, count)} sinyal BUY`;
      note(coverage, `Hingga ${date(period.last_observed_ms, quoteTime)} WIB`);
    }
    return row;
  }

  function render(report) {
    complete = report?.status === "complete";
    field("report").hidden = !report;
    if (!report) {
      status("Laporan uji paper batas waktu keluar BTC belum tersedia.");
      return;
    }

    status(statuses[report.status] ?? "Status uji paper sementara tidak tersedia.");
    field("period").textContent = `${date(report.started_ms)} – ${date(report.ends_ms)}`;
    field("observed").textContent = date(report.last_observed_ms, quoteTime);
    const fee = report.fee_bps == null ? "—" : format(Number(report.fee_bps) / 100, amount, "%/sisi");
    field("costs").textContent = `${format(report.order_limit_usdt, amount, " USDT")} · Fee ${fee}`;
    field("risk").textContent = `${format(report.stop_loss_pct, amount, "%")} · ${format(report.max_daily_loss_usdt, amount, " USDT")}`;
    field("rule").textContent = `Setiap batas waktu diperiksa sekali pada bid pertama dengan volume cukup dalam ${format(report.time_check_grace_seconds, count, " detik")} setelah 45 atau 90 menit sejak BUY terisi. SELL SMA dan aturan risiko didahulukan.`;
    field("rows").replaceChildren(...(report.periods ?? []).map(periodRow));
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
    if (field("report").hidden) status("Memuat uji paper batas waktu keluar BTC…");
    try {
      const response = await fetch("/api/research/timed-exit-paper", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Timed exit paper report ${response.status}`);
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

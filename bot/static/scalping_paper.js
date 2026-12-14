(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("scalping-paper");
  const field = (name) => document.getElementById(`scalping-paper-${name}`);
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

  function renderExitDetails(cell, arm, period) {
    note(cell, `${format(arm.time_exits, count)} SELL karena batas waktu · ${format(arm.late_time_exits, count)} terlambat`);
    if (arm.max_exit_delay_seconds > 0) {
      note(cell, `Keterlambatan terlama ${format(arm.max_exit_delay_seconds, amount, " detik")}`);
    }
    if (arm.blocked_time_exits > 0) {
      note(cell, `${format(arm.blocked_time_exits, count)} SELL karena waktu sempat tertahan`);
    }
    if (Number.isFinite(arm.open_deadline_ms)) {
      const ended = period.status === "complete" || period.status === "incomplete";
      const checkedAt = Math.min(Date.now(), period.ends_ms);
      const deadline = `${date(arm.open_deadline_ms, quoteTime)} WIB`;
      if (ended) note(cell, `Belum SELL saat periode berakhir · batas ${deadline}`);
      else if (checkedAt >= arm.open_deadline_ms) note(cell, `Belum SELL · melewati batas ${deadline}`);
      else note(cell, `Posisi terbuka · batas SELL ${deadline}`);
    }
  }

  function renderArm(row, arm, period, scalp = false) {
    const cell = row.insertCell();
    cell.className = "number";
    cell.textContent = format(arm?.net_usdt, signed, " USDT");
    if (!arm) return;
    note(cell, `Realisasi ${format(arm.realized_usdt, signed, " USDT")} · fee ${format(arm.fees_usdt, amount, " USDT")}`);
    note(cell, `Drawdown ${format(arm.drawdown_pct, amount, "%")}`);
    note(cell, `${format(arm.buys, count)} BUY · ${format(arm.completed_trades, count)} SELL`);
    note(cell, `${format(arm.daily_loss_halts, count)} hari mencapai ambang rugi`);
    if (scalp) renderExitDetails(cell, arm, period);
  }

  function renderCoverage(row, period) {
    const cell = row.insertCell();
    cell.textContent = "—";
    if (period.last_observed_ms == null) return;
    const baseline = period.arms?.baseline;
    const scalp = period.arms?.scalp;
    cell.textContent = `${format(period.quote_samples, count)} kutipan bid/ask`;
    note(cell, `Sinyal BUY · SMA 9/21 ${format(baseline?.buy_signals, count)} · scalping ${format(scalp?.buy_signals, count)}`);
    if (scalp) {
      note(cell, `${format(scalp.trend_filtered_buys, count)} tertolak oleh tren · ${format(scalp.trend_unavailable_buys, count)} tanpa data tren`);
    }
    note(cell, `Hingga ${date(period.last_observed_ms, quoteTime)} WIB`);
  }

  function periodRow(period) {
    const row = document.createElement("tr");
    const heading = document.createElement("th");
    heading.scope = "row";
    heading.textContent = `${date(period.starts_ms)} – ${date(period.ends_ms)}`;
    if (periodStatuses[period.status]) note(heading, periodStatuses[period.status]);
    row.append(heading);
    renderArm(row, period.arms?.baseline, period);
    renderArm(row, period.arms?.scalp, period, true);
    renderCoverage(row, period);
    return row;
  }

  function render(report) {
    complete = report?.status === "complete";
    field("report").hidden = !report;
    if (!report) {
      status("Laporan uji paper scalping BTC belum tersedia.");
      return;
    }

    status(statuses[report.status] ?? "Status uji paper sementara tidak tersedia.");
    field("period").textContent = `${date(report.started_ms)} – ${date(report.ends_ms)}`;
    field("observed").textContent = date(report.last_observed_ms, quoteTime);
    const fee = report.fee_bps == null ? "—" : format(Number(report.fee_bps) / 100, amount, "%/sisi");
    field("costs").textContent = `${format(report.order_limit_usdt, amount, " USDT")} · Fee ${fee}`;
    field("risk").textContent = `${format(report.stop_loss_pct, amount, "%")} · ${format(report.max_daily_loss_usdt, amount, " USDT")}`;
    const hold = format(report.max_hold_minutes, count, " menit");
    const delay = format(report.quote_interval_seconds, count, " detik");
    field("rule").textContent = `BUY scalping memerlukan SMA 9 di atas SMA 21 pada candle 15 menit yang sudah tutup. Jika posisi masih terbuka ${hold} setelah BUY terisi, bot mencoba SELL pada bid pertama yang bisa dieksekusi. SELL dihitung terlambat setelah ${delay} dari batas pegang.`;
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
    if (field("report").hidden) status("Memuat uji paper scalping BTC…");
    try {
      const response = await fetch("/api/research/scalping-paper", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Scalping paper report ${response.status}`);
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

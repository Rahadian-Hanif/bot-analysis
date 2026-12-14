(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("live-learning-paper");
  const field = (name) => document.getElementById(`live-learning-paper-${name}`);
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
    waiting: "Menunggu periode dan kutipan pertama.",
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
  const excludedReasons = {
    features_missing: "data candle kurang",
    feature_fetch_failed: "gagal mengambil candle",
    training_unavailable: "pelatihan tidak tersedia saat batas waktu",
    outside_sample_limit: "di luar rentang sampel",
    non_strategy_buy: "BUY di luar strategi",
    non_strategy_sell: "SELL di luar strategi",
    unconfirmed_timing: "waktu transaksi belum terverifikasi",
    fees_pending: "biaya belum terverifikasi",
    position_unclosed: "posisi belum ditutup",
    residual_exceeds_tolerance: "sisa BTC melebihi toleransi",
    ledger_mismatch: "catatan transaksi tidak cocok",
  };
  let request;
  let timer;
  let complete = false;

  function format(value, formatter, suffix = "") {
    if (value == null || value === "") return "—";
    const parsed = Number(value);
    return Number.isFinite(parsed) ? formatter.format(parsed) + suffix : "—";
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

  function trainingCell(row, training) {
    const cell = row.insertCell();
    if (!training) {
      cell.textContent = "Menunggu periode";
      return;
    }
    if (training.state === "unavailable") {
      cell.textContent = "Data pelatihan tidak tersedia";
    } else {
      cell.textContent = `${format(training.examples, count)} posisi · ${training.state === "ready" ? "Model siap" : "Sampel belum cukup"}`;
      note(cell, `${format(training.wins, count)} untung · ${format(training.losses, count)} rugi · ${format(training.breakeven, count)} impas`);
    }
    let other = 0;
    for (const [reason, total] of Object.entries(training.excluded ?? {})) {
      if (total <= 0) continue;
      if (Object.hasOwn(excludedReasons, reason)) {
        note(cell, `${format(total, count)} dikecualikan · ${excludedReasons[reason]}`);
      } else {
        other += total;
      }
    }
    if (other > 0) note(cell, `${format(other, count)} dikecualikan · pemeriksaan lain`);
    if (training.cutoff_ms != null) note(cell, `Data hingga ${date(training.cutoff_ms)} WIB`);
  }

  function strategy(row, result) {
    const cell = row.insertCell();
    cell.className = "number";
    cell.textContent = format(result?.net_usdt, signed, " USDT");
    if (!result) return;
    note(cell, `Realisasi ${format(result.realized_usdt, signed, " USDT")}`);
    note(cell, `Drawdown ${format(result.drawdown_pct, amount, "%")}`);
    note(cell, `${format(result.completed_trades, count)} SELL terlaksana`);
  }

  function coverageCell(row, period) {
    const cell = row.insertCell();
    cell.textContent = "—";
    if (period.last_observed_ms == null) return;
    cell.textContent = `${format(period.quote_samples, count)} kutipan · ${format(period.buy_signals, count)} sinyal BUY`;
    note(cell, `${format(period.filtered_buys, count)} ditolak penyaring · ${format(period.unscored_buys, count)} tanpa skor`);
    const outcomes = period.filtered_outcomes;
    if (outcomes && period.filtered_buys > 0) {
      note(cell, `${format(outcomes.avoided_losses, count)} rugi dihindari · ${format(outcomes.missed_gains, count)} peluang untung terlewat · ${format(outcomes.breakeven, count)} impas`);
      if (outcomes.unresolved > 0) {
        note(cell, `${format(outcomes.unresolved, count)} belum ada hasil SELL pembanding`);
      }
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
    trainingCell(row, period.training);
    strategy(row, period.arms?.baseline);
    strategy(row, period.arms?.candidate);
    coverageCell(row, period);
    return row;
  }

  function render(report) {
    complete = report?.status === "complete";
    field("report").hidden = !report;
    if (!report) {
      status("Laporan uji penyaring BUY belum tersedia.");
      return;
    }

    status(statuses[report.status] ?? "Status uji paper sementara tidak tersedia.");
    field("period").textContent = `${date(report.started_ms)} – ${date(report.ends_ms)}`;
    const fee = report.fee_bps == null ? "—" : format(Number(report.fee_bps) / 100, amount, "%/sisi");
    field("costs").textContent = `${format(report.order_limit_usdt, amount, " USDT")} · Fee ${fee}`;
    field("risk").textContent = `${format(report.stop_loss_pct, amount, "%")} · ${format(report.max_daily_loss_usdt, amount, " USDT")}`;
    const periods = report.periods ?? [];
    const observed = periods.reduce((latest, period) => Math.max(latest, period.last_observed_ms ?? 0), 0);
    field("observed").textContent = date(observed || null, quoteTime);
    const rule = field("rule");
    rule.textContent = `Model perlu minimal ${format(report.min_examples, count)} posisi live yang valid, termasuk ${format(report.min_class_examples, count)} posisi untung dan ${format(report.min_class_examples, count)} posisi impas atau rugi. BUY lolos bila minimal ${format(report.min_profit_pct, amount, "%")} dari ${format(report.neighbors, count)} contoh serupa untung dan rata-rata laba bersihnya positif.`;
    rule.hidden = false;
    field("rows").replaceChildren(...periods.map(periodRow));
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
    if (field("report").hidden) status("Memuat uji penyaring BUY…");
    try {
      const response = await fetch("/api/research/live-learning-paper", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Live learning paper report ${response.status}`);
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

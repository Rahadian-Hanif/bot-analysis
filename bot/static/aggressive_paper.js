(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("aggressive-paper");
  const field = (name) => document.getElementById(`aggressive-paper-${name}`);
  const refresh = field("refresh");
  const periods = field("period");
  const count = new Intl.NumberFormat("id-ID");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const time = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", dateStyle: "medium", timeStyle: "short",
  });
  const periodTime = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", dateStyle: "short", timeStyle: "short",
  });
  const reportStates = {
    waiting: "Menunggu awal periode uji.",
    running: "Perbandingan berjalan. Hasil masih sementara.",
    complete: "Periode uji selesai.",
  };
  const experimentStates = {
    waiting: "Menunggu data pasar",
    running: "Berjalan",
    complete: "Selesai",
    incomplete: "Cakupan parsial",
    stale: "Kutipan terlambat",
    no_data: "Data pasar belum tersedia",
    insufficient_samples: "Sampel model belum cukup",
    model_unavailable: "Model pembanding belum tersedia",
  };
  let request;
  let timer;
  let latestReport;
  let selectedPeriod;

  function format(value, formatter, unit = "") {
    if (value == null || value === "") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? formatter.format(number) + unit : "—";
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

  function note(cell, message) {
    if (!message) return;
    const child = document.createElement("small");
    child.className = "subtle";
    child.textContent = message;
    cell.append(child);
  }

  function armCell(row, arm, rule) {
    const cell = row.insertCell();
    const result = document.createElement("strong");
    const net = Number(arm?.net_usdt);
    result.className = "pnl-value";
    result.dataset.pnl = net > 0 ? "gain" : net < 0 ? "loss" : "flat";
    result.textContent = format(arm?.net_usdt, signed, " USDT");
    cell.append(result);
    if (arm) {
      note(cell, `Drawdown ${format(arm.drawdown_pct, amount, "%")} · ${format(arm.completed_trades, count)} SELL`);
      if (arm.daily_loss_halts > 0) {
        note(cell, `${format(arm.daily_loss_halts, count)} hari mencapai ambang rugi`);
      }
    }
    note(cell, rule);
  }

  function experimentRow(experiment) {
    const row = document.createElement("tr");
    const heading = document.createElement("th");
    heading.scope = "row";
    heading.textContent = experiment.label;
    note(heading, experiment.market);
    row.append(heading);

    armCell(row, experiment.arms?.current, experiment.current_rule);
    armCell(row, experiment.arms?.aggressive, experiment.aggressive_rule);

    const coverage = row.insertCell();
    coverage.textContent = experimentStates[experiment.status] ?? "Status belum tersedia";
    if (experiment.quote_samples > 0) {
      note(coverage, `${format(experiment.quote_samples, count)} kutipan bid/ask`);
    }
    if (experiment.last_observed_ms != null) {
      note(coverage, `Hingga ${date(experiment.last_observed_ms)} WIB`);
    }
    return row;
  }

  function renderPeriod(report) {
    const windows = report.periods ?? [];
    const running = windows.find((period) => period.status === "running");
    const latest = windows.findLast((period) => period.status !== "waiting");
    const chosen = windows.find((period) => String(period.starts_ms) === selectedPeriod) ?? running ?? latest ?? windows[0];
    const values = [...periods.options];
    if (values.length !== windows.length || windows.some((period, i) => values[i].value !== String(period.starts_ms))) {
      periods.replaceChildren(...windows.map((period) => {
        const option = document.createElement("option");
        option.value = String(period.starts_ms);
        option.textContent = `${date(period.starts_ms, periodTime)} – ${date(period.ends_ms, periodTime)}`;
        return option;
      }));
    }
    periods.value = chosen ? String(chosen.starts_ms) : "";
    field("period-status").textContent = chosen ? (experimentStates[chosen.status] ?? "—") : "—";
    field("rows").replaceChildren(...(chosen?.experiments ?? []).map(experimentRow));
  }

  function render(report) {
    latestReport = report;
    field("report").hidden = !report;
    if (!report) {
      status("Laporan varian agresif belum tersedia.");
      return;
    }

    status(reportStates[report.status] ?? "Status perbandingan sementara tidak tersedia.");
    const fee = report.fee_bps == null ? "—" : format(Number(report.fee_bps) / 100, amount, "% per sisi");
    field("costs").textContent = `${format(report.order_limit_usdt, amount, " USDT")} · Biaya ${fee}`;
    field("loss").textContent = format(report.max_daily_loss_usdt, amount, " USDT");
    renderPeriod(report);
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
    if (field("report").hidden) status("Memuat perbandingan varian agresif…");
    try {
      const response = await fetch("/api/research/aggressive-paper", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Aggressive paper report ${response.status}`);
      const payload = await response.json();
      if (!controller.signal.aborted) render(payload.report);
    } catch {
      if (!controller.signal.aborted) {
        status(field("report").hidden ? "Laporan sementara tidak tersedia. Coba segarkan."
          : "Pembaruan gagal. Hasil terakhir masih tampil.", "error");
      }
    } finally {
      request = null;
      refresh.disabled = false;
      section.setAttribute("aria-busy", "false");
      if (active() && latestReport?.status !== "complete") {
        timer = window.setTimeout(load, controller.signal.aborted ? 0 : 60_000);
      }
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
  periods.addEventListener("change", () => {
    selectedPeriod = periods.value;
    if (latestReport) renderPeriod(latestReport);
  });
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

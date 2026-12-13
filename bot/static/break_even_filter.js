(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("break-even-filter");
  const field = (name) => document.getElementById(`break-even-filter-${name}`);
  const refresh = field("refresh");
  const count = new Intl.NumberFormat("id-ID");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const horizonLabels = { 45: "45 menit", 120: "2 jam", 240: "4 jam" };
  const dateFormat = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
  let request;

  function format(value, formatter, suffix = "") {
    if (value == null || value === "") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? `${formatter.format(number)}${suffix}` : "—";
  }

  function date(timestamp) {
    return Number.isFinite(timestamp) ? dateFormat.format(timestamp) : "—";
  }

  function status(message, state = "") {
    const node = field("status");
    node.textContent = message;
    node.dataset.state = state;
    node.hidden = !message;
  }

  function results(side, metrics) {
    field(`${side}-net`).textContent = format(metrics.net_usdt, signed, " USDT");
    field(`${side}-drawdown`).textContent = format(metrics.drawdown_pct, amount, "%");
    field(`${side}-trades`).textContent = format(metrics.completed_trades, count);
    field(`${side}-buys`).textContent = format(metrics.buy_entries, count);
  }

  function buyAudit(audit) {
    const horizons = audit?.horizons ?? [];
    field("audit-table").hidden = !horizons.length;
    field("audit-samples").textContent = horizons.length
      ? `${format(audit.buy_signals, count)} sinyal BUY. Sinyal dinilai jika akhir horizon masih dalam periode uji.`
      : "Audit BUY per horizon belum tersedia.";
    const rows = horizons.map((horizon) => {
      const row = document.createElement("tr");
      const label = document.createElement("th");
      label.scope = "row";
      label.textContent = horizonLabels[horizon.minutes];
      row.append(label);
      for (const value of [
        `${format(horizon.breakeven_count, count)} / ${format(horizon.eligible_signals, count)}`,
        format(horizon.breakeven_pct, amount, "%"),
        format(horizon.median_net_usdt, signed, " USDT"),
      ]) {
        const cell = row.insertCell();
        cell.className = "number";
        cell.textContent = value;
      }
      return row;
    });
    field("audit-rows").replaceChildren(...rows);
  }

  function render(report) {
    const available = Boolean(report?.baseline && report?.candidate);
    field("report").hidden = !available;
    if (!available) {
      status("Laporan uji biaya impas belum tersedia.");
      return;
    }
    field("market").textContent = [report.market, report.interval].filter(Boolean).join(" · ") || "—";
    field("period").textContent = `${date(report.start_ms)} – ${date(report.end_ms)}`;
    field("threshold").textContent = format(report.break_even_bps, amount, " bps");
    field("peak").textContent = format(report.max_estimated_move_bps, signed, " bps");
    field("costs").textContent = [
      `Fee ${format(report.fee_bps, amount, " bps/sisi")}`,
      `Spread ${format(report.spread_bps, amount, " bps")}`,
      `Slippage ${format(report.slippage_bps, amount, " bps/sisi")}`,
    ].join(" · ");
    field("samples").textContent = [
      `Median ${format(report.horizon_minutes, count, " menit")} dari ${format(report.neighbors, count)} sinyal terdekat`,
      `${format(report.train_samples, count)} sampel latih`,
      `${format(report.accepted_signals, count)} dari ${format(report.test_buy_signals, count)} sinyal BUY lolos`,
    ].join(" · ");
    results("baseline", report.baseline);
    results("candidate", report.candidate);
    buyAudit(report.buy_audit);
    status("");
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  async function load() {
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    refresh.disabled = true;
    section.setAttribute("aria-busy", "true");
    if (field("report").hidden) status("Memuat hasil uji biaya impas…");
    try {
      const response = await fetch("/api/research/break-even-filter", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Break-even filter report ${response.status}`);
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
      if (controller.signal.aborted && active()) load();
    }
  }

  function updateVisibility() {
    if (active()) load();
    else request?.abort();
  }

  refresh.addEventListener("click", load);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

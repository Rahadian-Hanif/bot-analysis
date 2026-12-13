(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("two-hour-paper");
  const field = (name) => document.getElementById(`two-hour-paper-${name}`);
  const refresh = field("refresh");
  const count = new Intl.NumberFormat("id-ID");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const dateFormat = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
  const stateLabels = {
    waiting: "Menunggu candle tertutup dari periode baru.",
    running: "Uji paper berjalan. Hasil masih sementara.",
    complete: "Periode uji selesai.",
  };
  let request;
  let timer;
  let complete = false;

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
    field(`${side}-net`).textContent = format(metrics?.net_usdt, signed, " USDT");
    field(`${side}-drawdown`).textContent = format(metrics?.drawdown_pct, amount, "%");
    field(`${side}-trades`).textContent = format(metrics?.completed_trades, count);
    field(`${side}-buys`).textContent = format(metrics?.buy_entries, count);
  }

  function render(report) {
    complete = report?.status === "complete";
    field("report").hidden = !report;
    if (!report) {
      status("Laporan uji paper BUY horizon 2 jam belum tersedia.");
      return;
    }

    const message = stateLabels[report.status] ?? "Status uji paper belum tersedia.";
    const candidateNote = report.candidate?.buy_entries === 0 ? " Kandidat belum membuka posisi."
      : report.candidate?.completed_trades === 0 ? " Kandidat belum menyelesaikan transaksi." : "";
    status(message + candidateNote);
    field("market").textContent = [report.market, report.interval].filter(Boolean).join(" · ") || "—";
    field("period").textContent = `${date(report.start_ms)} – ${date(report.end_ms)}`;
    field("observed").textContent = date(report.observed_until_ms);
    field("generated").textContent = date(report.generated_ms);
    field("threshold").textContent = format(report.break_even_bps, amount, " bps");
    field("costs").textContent = [
      `Fee ${format(report.fee_bps, amount, " bps/sisi")}`,
      `Spread ${format(report.spread_bps, amount, " bps")}`,
      `Slippage ${format(report.slippage_bps, amount, " bps/sisi")}`,
    ].join(" · ");

    const samples = [`${format(report.train_samples, count)} sampel latih`,
      `${format(report.neighbors, count)} sinyal serupa per perkiraan`];
    if (report.test_buy_signals != null && report.accepted_signals != null) {
      samples.push(`${format(report.accepted_signals, count)} dari ${format(report.test_buy_signals, count)} sinyal BUY lolos penyaring`);
    }
    field("samples").textContent = samples.join(" · ");
    field("results").hidden = !report.baseline || !report.candidate;
    results("baseline", report.baseline);
    results("candidate", report.candidate);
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
    if (field("report").hidden) status("Memuat hasil uji paper BUY horizon 2 jam…");
    try {
      const response = await fetch("/api/research/two-hour-paper", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Two-hour paper report ${response.status}`);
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

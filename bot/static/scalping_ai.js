(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("scalping-ai");
  const field = (name) => document.getElementById(`scalping-ai-${name}`);
  const refresh = field("refresh");
  const count = new Intl.NumberFormat("id-ID");
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4, signDisplay: "exceptZero" });
  const dateTime = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", dateStyle: "medium", timeStyle: "short",
  });
  const modes = {
    collect: "Pengumpulan data live",
    off: "Belum aktif",
    unknown: "Belum terverifikasi",
  };
  const models = {
    ready: "Siap dievaluasi",
    insufficient_samples: "Sampel belum cukup",
    unavailable: "Data sementara tidak tersedia",
  };

  let request;
  let timer;

  function format(value, numberFormat, unit = "") {
    if (value == null || value === "") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? numberFormat.format(number) + unit : "—";
  }

  function date(value) {
    return Number.isFinite(value) ? dateTime.format(value) : "—";
  }

  function setField(name, value) {
    field(name).textContent = value;
  }

  function notice(message, state = "") {
    const element = field("message");
    element.textContent = message;
    element.dataset.state = state;
    element.hidden = !message;
  }

  function renderRisk(risk) {
    const losses = format(risk?.losing_positions, count);
    const average = format(risk?.mean_closed_loss_usdt, amount, " USDT");
    const worst = format(risk?.worst_closed_loss_usdt, amount, " USDT");
    if (!risk) setField("risk", "—");
    else if (risk.losing_positions === 0) setField("risk", "0 posisi rugi");
    else setField("risk", `${losses} posisi · rata-rata ${average} · terbesar ${worst}`);
  }

  function renderEvaluation(evaluation) {
    const table = field("evaluation");
    table.hidden = !(evaluation?.scored_positions > 0);
    if (table.hidden) return;
    setField("scored", format(evaluation.scored_positions, count));
    setField("actions", `${format(evaluation.would_buy, count)} BUY · ${format(evaluation.would_skip, count)} lewati`);
    setField("outcomes", `${format(evaluation.avoided_losses, count)} rugi dihindari · ${format(evaluation.missed_wins, count)} untung terlewat`);
    const netBaseline = format(evaluation.net_baseline_usdt, signed, " USDT");
    const netSelected = format(evaluation.net_selected_usdt, signed, " USDT");
    setField("comparison", `Semua ${netBaseline} · pilihan AI ${netSelected}`);
    const worstBaseline = format(evaluation.worst_baseline_loss_usdt, amount, " USDT");
    const worstSelected = format(evaluation.worst_selected_loss_usdt, amount, " USDT");
    setField("worst", `Semua ${worstBaseline} · pilihan AI ${worstSelected}`);
  }

  function render(report) {
    field("report").hidden = !report;
    if (!report) {
      notice("Laporan AI scalping BTC belum tersedia.");
      return;
    }
    notice("");
    setField("mode", modes[report.mode] ?? modes.unknown);
    setField("model", models[report.status] ?? models.unavailable);
    setField("cutoff", date(report.cutoff_ms));
    setField("generated", date(report.generated_ms));
    const outcomes = `${format(report.wins, count)} untung · ${format(report.losses, count)} rugi · ${format(report.breakeven, count)} impas`;
    setField("examples", `${format(report.examples, count)} posisi · ${outcomes}`);
    setField("closed", format(report.closed_positions, count));
    setField("net", report.closed_positions > 0 ? format(report.closed_net_usdt, signed, " USDT") : "—");

    const readiness = field("readiness");
    readiness.hidden = report.status !== "insufficient_samples";
    if (!readiness.hidden) {
      const total = format(report.min_examples, count);
      const perClass = format(report.min_class_examples, count);
      readiness.textContent = `Pelatihan perlu minimal ${total} posisi, termasuk ${perClass} posisi untung dan ${perClass} posisi impas atau rugi.`;
    }

    renderRisk(report.closed_positions > 0 ? report.risk : null);
    renderEvaluation(report.evaluation);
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
    if (field("report").hidden) notice("Memuat laporan AI scalping BTC…");
    try {
      const response = await fetch("/api/research/scalping-ai", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]),
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`Scalping AI report ${response.status}`);
      const payload = await response.json();
      if (!controller.signal.aborted) render(payload.report);
    } catch {
      if (!controller.signal.aborted) {
        const message = field("report").hidden ? "Laporan sementara tidak tersedia. Coba segarkan."
          : "Pembaruan gagal. Hasil terakhir masih tampil.";
        notice(message, "error");
      }
    } finally {
      request = null;
      refresh.disabled = false;
      section.setAttribute("aria-busy", "false");
      if (active()) timer = window.setTimeout(load, controller.signal.aborted ? 0 : 60_000);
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

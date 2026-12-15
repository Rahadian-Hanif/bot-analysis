(() => {
  "use strict";

  const tab = document.getElementById("evaluation-view");
  const section = document.getElementById("hold-trial");
  const field = (name) => document.getElementById(`hold-trial-${name}`);
  const metric = field("metric");
  const picker = field("picker");
  const durations = [15, 30, 60, 120];
  const columns = [["strict", false], ["dynamic", false], ["strict", true], ["dynamic", true]];
  const number = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 6 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 6, signDisplay: "exceptZero" });
  const pct = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const dates = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
  });
  const statuses = {
    waiting: "Menunggu awal uji", running: "Berjalan", stale: "Kutipan terlambat",
    complete: "Selesai", incomplete: "Selesai dengan data parsial",
  };
  const models = { ready: "Model siap", insufficient_samples: "Sampel belum cukup", training: "Melatih model" };
  let report;
  let timer;
  let request;

  function format(value, formatter = number, suffix = "") {
    if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
    return formatter.format(Number(value)) + suffix;
  }

  function bps(value) {
    return format(value == null ? null : value / 100, pct, "%");
  }

  function append(node, text, className = "subtle") {
    const detail = document.createElement("small");
    detail.className = className;
    detail.textContent = text;
    node.append(detail);
    return detail;
  }

  function pnl(node, value) {
    node.classList.add("pnl-value");
    node.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "flat";
    node.textContent = format(value, signed);
  }

  function durationRow(minutes) {
    const row = document.createElement("tr");
    const heading = document.createElement("th");
    heading.scope = "row";
    heading.textContent = `${minutes} menit`;
    row.append(heading);
    return row;
  }

  function result(cell, arm) {
    cell.className = "number";
    if (!arm) {
      cell.textContent = "—";
      return;
    }
    const traded = arm.buys > 0;
    if (arm.baseline) cell.classList.add("hold-control");
    if (metric.value === "net") {
      pnl(cell, traded ? arm.net_usdt : null);
      if (!arm.baseline && arm.delta_net_usdt != null) {
        pnl(append(cell, "", "execution"), arm.delta_net_usdt);
      }
    } else if (metric.value === "realized") {
      pnl(cell, arm.realized_usdt);
      if (traded) append(cell, `Biaya ${format(arm.fees_usdt)}`);
    } else if (metric.value === "mean") {
      pnl(cell, arm.avg_realized_usdt);
      if (arm.completed_trades > 0) append(cell, `${format(arm.completed_trades)} posisi`);
    } else if (metric.value === "risk") {
      cell.textContent = format(traded ? arm.drawdown_pct : null, pct, "%");
    } else if (metric.value === "orders") {
      cell.textContent = `${format(arm.buys)} / ${format(arm.completed_trades)}`;
      if (arm.completed_trades > 0) append(cell, `${format(arm.wins)} untung`);
    } else {
      cell.textContent = [arm.blocked_trend, arm.blocked_ai, arm.blocked_risk].map(n => format(n)).join(" / ");
    }
    if (arm.baseline) append(cell, "Acuan");
    if (arm.open_position_ms) append(cell, "Terbuka", "execution hold-open");
  }

  function renderResults() {
    if (!report) return;
    const notes = {
      net: "Angka kecil menunjukkan selisih terhadap acuan dalam USDT. Neto mencakup sisa BTC dan posisi terbuka pada bid terakhir setelah biaya jual. Tanda — berarti belum ada BUY atau data belum tersedia.",
      realized: "Realisasi mencakup SELL parsial setelah biaya. Biaya di bawahnya mencakup seluruh BUY dan SELL.",
      mean: "Rata-rata realisasi bersih per posisi selesai. Perhatikan jumlah posisi di bawah setiap hasil.",
      risk: `Penurunan maksimum dari puncak ekuitas masing-masing simulasi. Saldo awal ${format(report.initial_cash_usdt)} USDT per strategi.`,
      orders: "BUY terisi / posisi selesai. Posisi terbuka masih dapat berubah hingga SELL selesai.",
      blocks: "Urutan hitungan per strategi adalah tren / AI / risiko atau posisi yang masih terbuka.",
    };
    field("note").textContent = notes[metric.value];
    field("rows").replaceChildren(...durations.map(minutes => {
      const row = durationRow(minutes);
      for (const [trend, ai] of columns) {
        const arm = report.arms?.find(a => a.hold_minutes === minutes && a.trend === trend && a.ai === ai);
        result(row.insertCell(), arm);
      }
      return row;
    }));
  }

  function renderSignal() {
    const item = report?.decisions?.[picker.selectedIndex];
    if (!item) return;
    const trend = item.recovering ? " · Tren mulai pulih" : "";
    field("gap").textContent = `Selisih SMA 9/21 pada 15 menit ${bps(item.trend_gap_bps)}${trend} · Perlu naik ${bps(item.required_rise_bps)} untuk impas`;
    field("action").textContent = [`Acuan · ${item.baseline_action ?? "—"}`, item.baseline_reason].filter(Boolean).join(" · ");
    field("counts").textContent = `${format(item.bought)} dari 16 strategi membeli. Dilewati karena tren ${format(item.blocked_trend)} · AI ${format(item.blocked_ai)} · Risiko atau posisi ${format(item.blocked_risk)}.`;
    field("scores").replaceChildren(...durations.map(minutes => {
      const row = durationRow(minutes);
      const score = item.horizons?.[minutes];
      const cell = () => {
        const node = row.insertCell();
        node.className = "number";
        return node;
      };
      cell().textContent = bps(score?.volatility_bps);
      const rate = cell();
      rate.textContent = format(score?.probability == null ? null : score.probability * 100, pct, "%");
      if (score?.neighbors) append(rate, `${format(score.neighbors)} pembanding`);
      pnl(cell(), score?.expected_net_usdt);
      const reason = row.insertCell();
      reason.className = "reason-cell";
      reason.dataset.admitted = String(score?.admitted === true);
      reason.textContent = score?.reason ?? "Belum dinilai";
      return row;
    }));
  }

  function renderHistory(decisions) {
    const latest = decisions[0];
    field("history").hidden = !latest;
    if (!latest) return;
    field("latest").textContent = `Terakhir ${format(latest.observed_ms, dates)} WIB`;
    const previous = picker.selectedIndex > 0 ? picker.value : null;
    picker.replaceChildren(...decisions.map(item => new Option(format(Number(item.signal_ms) + 1, dates), item.signal_ms)));
    if (previous && decisions.some(d => String(d.signal_ms) === previous)) picker.value = previous;
    renderSignal();
  }

  function render(data) {
    report = data;
    const status = field("status");
    field("report").hidden = !report;
    field("period").textContent = report ? `${format(report.started_ms, dates)} – ${format(report.ends_ms, dates)} WIB` : "";
    status.dataset.state = ["complete", "running"].includes(report?.status) ? "ready" : "waiting";
    status.textContent = statuses[report?.status] ?? "Menunggu laporan uji BTC.";
    if (!report) return;
    if (report.last_observed_ms) {
      status.textContent += ` · ${format(report.quote_samples)} kutipan · Terakhir ${format(report.last_observed_ms, dates)} WIB`;
    }
    if (report.missing_context_samples > 0) {
      status.textContent += ` · ${format(report.missing_context_samples)} kutipan tanpa candle lengkap`;
    }
    field("risk").textContent = `${format(report.order_limit_usdt)} USDT per BUY · Maks. ${format(report.max_daily_buys)} BUY/hari WIB · Ambang rugi ${format(report.max_daily_loss_usdt)} USDT/hari · Stop-loss ${format(report.stop_loss_pct, pct, "%")} · Biaya ${bps(report.fee_bps)} per sisi`;
    const model = report.model;
    field("model").textContent = `${models[model?.status] ?? "Model belum tersedia"} · ${format(model?.samples)} sampel`;
    field("training").textContent = `AI memakai 25 persilangan serupa sebelum ${format(model?.cutoff_ms, dates)} WIB. Syaratnya dua kali volatilitas mencapai kenaikan impas, minimal 3 pembanding untung dan rata-rata hasil bersih positif. Ambang impas mencakup spread, biaya dan estimasi slippage ${bps(report.slippage_bps)} per sisi. Peluang untung menunjukkan frekuensi historis setelah biaya selama durasi terkait hingga SELL atau batas waktu.`;
    field("signals").textContent = report.buy_signals
      ? `${format(report.buy_signals)} sinyal BUY 5 menit sejak awal uji.`
      : "Belum ada sinyal BUY 5 menit pada periode ini.";
    renderResults();
    renderHistory(report.decisions ?? []);
  }

  function active() {
    return !tab.hidden && document.visibilityState !== "hidden";
  }

  async function load() {
    if (!active() || request) return;
    window.clearTimeout(timer);
    const controller = new AbortController();
    request = controller;
    section.setAttribute("aria-busy", "true");
    field("refresh").disabled = true;
    let done = false;
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]);
      const response = await fetch("/api/research/hold-trial", { cache: "no-store", signal });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const payload = await response.json();
      if (controller.signal.aborted) return;
      render(payload.report);
      done = ["complete", "incomplete"].includes(report?.status);
    } catch {
      if (controller.signal.aborted) return;
      const status = field("status");
      status.dataset.state = "offline";
      status.textContent = field("report").hidden
        ? "Laporan gagal dimuat. Coba segarkan." : "Pembaruan gagal. Hasil terakhir masih tampil.";
    } finally {
      if (request === controller) {
        request = null;
        field("refresh").disabled = false;
        section.setAttribute("aria-busy", "false");
        if (active() && !done) timer = window.setTimeout(load, 30000);
      }
    }
  }

  function updateVisibility() {
    if (active()) return load();
    window.clearTimeout(timer);
    request?.abort();
    request = null;
    field("refresh").disabled = false;
    section.setAttribute("aria-busy", "false");
  }

  metric.addEventListener("change", renderResults);
  picker.addEventListener("change", renderSignal);
  field("refresh").addEventListener("click", load);
  tab.addEventListener("dashboard:tab-activated", updateVisibility);
  tab.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

(() => {
  "use strict";

  const tab = document.getElementById("evaluation-view");
  const section = document.getElementById("exit-trial");
  const field = name => document.getElementById(`exit-trial-${name}`);
  const filter = field("filter");
  const metric = field("metric");
  const picker = field("picker");
  const status = field("status");
  const durations = [15, 30, 60, 120, 180, 240];
  const number = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 8 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 6, signDisplay: "exceptZero" });
  const percent = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const time = { timeZone: "Asia/Jakarta", hour: "2-digit", minute: "2-digit" };
  const dates = new Intl.DateTimeFormat("id-ID", { ...time, day: "numeric", month: "short" });
  const clock = new Intl.DateTimeFormat("id-ID", { ...time, second: "2-digit" });
  const statuses = {
    waiting: "Menunggu awal uji", running: "Berjalan", stale: "Kutipan terlambat",
    complete: "Selesai", incomplete: "Selesai dengan data parsial",
  };
  let report;
  let timer;
  let request;

  function format(value, formatter = number, suffix = "") {
    if (value == null || value === "" || !Number.isFinite(Number(value))) return "—";
    return formatter.format(Number(value)) + suffix;
  }

  function bps(value) {
    return format(value == null ? null : value / 100, percent, "%");
  }

  function pnl(node, value, unit = "") {
    node.textContent = format(value, signed, unit);
    node.classList.add("pnl-value");
    node.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "flat";
  }

  function note(cell, text, kind = "subtle") {
    const detail = document.createElement("small");
    detail.className = kind;
    detail.textContent = text;
    cell.append(detail);
    return detail;
  }

  function rowFor(minutes) {
    const row = document.createElement("tr");
    const label = document.createElement("th");
    label.scope = "row";
    label.textContent = `${minutes} mnt`;
    row.append(label);
    return row;
  }

  function showArm(cell, arm) {
    cell.className = "number";
    if (!arm) {
      cell.textContent = "—";
      return;
    }
    const traded = arm.buys > 0;
    if (arm.baseline) cell.classList.add("exit-control");
    if (metric.value === "net") {
      pnl(cell, traded ? arm.net_usdt : null);
      if (arm.baseline) note(cell, "Acuan");
      else if (arm.delta_net_usdt != null) pnl(note(cell, "", "execution"), arm.delta_net_usdt);
    } else if (metric.value === "realized") {
      pnl(cell, arm.realized_usdt);
      if (traded) note(cell, `Biaya ${format(arm.fees_usdt)}`);
    } else if (metric.value === "orders") {
      cell.textContent = `${format(arm.buys)} / ${format(arm.completed_trades)}`;
      if (arm.completed_trades) note(cell, `${format(arm.wins)} untung`);
      if (arm.deferred) note(cell, `${format(arm.deferred)} SELL ditunda`);
    } else if (metric.value === "risk") {
      cell.textContent = format(traded ? arm.drawdown_pct : null, percent, "%");
    } else if (metric.value === "blocks") {
      cell.textContent = [arm.blocked_trend, arm.blocked_ai, arm.blocked_risk].map(v => format(v)).join(" / ");
    } else {
      cell.className = "exit-reason";
      cell.textContent = arm.last_exit_reason || "—";
    }
    if (arm.open_position_ms) {
      const open = arm.defer_until_ms ? `Tunda s.d. ${format(arm.defer_until_ms, clock)} WIB`
        : arm.pending_exit ? "Menunggu bid" : "Terbuka";
      note(cell, open, "execution exit-wait");
    }
  }

  function renderArms() {
    if (!report) return;
    const trend = filter.value.startsWith("dynamic") ? "dynamic" : "strict";
    const ai = filter.value.endsWith("-ai");
    const arms = report.arms.filter(a => a.trend === trend && a.ai === ai);
    const net = metric.value === "net";
    field("difference").hidden = !net;
    field("rows").replaceChildren(...durations.map(minutes => {
      const row = rowFor(minutes);
      const pair = arms.filter(a => a.hold_minutes === minutes);
      const sma = pair.find(a => !a.adaptive_sell);
      const adaptive = pair.find(a => a.adaptive_sell);
      showArm(row.insertCell(), sma);
      showArm(row.insertCell(), adaptive);
      if (net) {
        const diff = row.insertCell();
        diff.className = "number";
        pnl(diff, adaptive?.paired_delta_usdt);
      }
      return row;
    }));
    const hints = {
      net: "Neto setelah biaya dalam USDT, termasuk sisa BTC dan posisi terbuka pada bid terakhir. Angka kecil menunjukkan selisih terhadap acuan. Kolom terakhir membandingkan dua aturan SELL pada durasi yang sama. Tanda — berarti belum ada transaksi atau data belum tersedia.",
      realized: "Realisasi setelah biaya, termasuk SELL parsial. Rincian biaya mencakup semua BUY dan SELL.",
      orders: "BUY terisi / posisi selesai. Setiap strategi mengelola saldo paper sendiri.",
      risk: `Penurunan maksimum dari puncak ekuitas. Saldo awal ${format(report.initial_cash_usdt)} USDT per strategi.`,
      blocks: "Urutan jumlah BUY yang dilewati adalah tren / AI / risiko atau posisi yang masih terbuka.",
      reason: "Alasan SELL terbaru pada masing-masing strategi. Posisi terbuka bisa berasal dari BUY berikutnya.",
    };
    field("note").textContent = hints[metric.value];
  }

  function showOutcome(cell, outcome) {
    cell.className = "number";
    if (outcome?.reason) {
      const bid = outcome.bid == null ? "" : ` · Bid ${format(outcome.bid, number, " USDT")}`;
      cell.title = outcome.reason + bid;
    }
    if (outcome?.status === "closed") {
      pnl(cell, outcome.net_usdt);
      if (outcome.at_ms) note(cell, format(outcome.at_ms, clock));
      return;
    }
    const labels = { pending: "Menunggu", missing: "Data kurang", blocked: "Terhalang" };
    cell.textContent = labels[outcome?.status] ?? "—";
    if (outcome?.status === "pending") cell.classList.add("exit-wait");
    else cell.classList.add("subtle");
  }

  function renderScenario() {
    const item = report?.shadow?.rows?.[picker.selectedIndex];
    if (!item) return;
    const example = item.skipped > 1 ? "Salah satu alasan" : "Alasan";
    field("reason").textContent = `Dilewati ${format(item.skipped)} dari ${report.arms.length} strategi · ${example} · ${item.reason || "Belum tersedia"}`;
    const entry = [`Diamati ${format(item.observed_ms, clock)} WIB`, `Ask ${format(item.ask, number, " USDT")}`];
    if (item.entered) entry.push(format(item.quantity_btc, number, " BTC"), `${format(item.samples)} kutipan`);
    field("entry").textContent = entry.join(" · ");
    field("blocked").hidden = item.entered;
    field("outcomes").hidden = !item.entered;
    if (!item.entered) {
      field("blocked").textContent = item.entry_block || "BUY hipotetis tidak dapat dijalankan.";
      return;
    }
    const peak = field("peak");
    peak.textContent = "Neto tertinggi yang teramati ";
    const value = document.createElement("strong");
    pnl(value, item.best_net_usdt, " USDT");
    peak.append(value);
    if (item.best_ms) peak.append(` · ${format(item.best_ms, dates)} WIB`);
    if (item.best_bid != null) peak.append(` · Bid ${format(item.best_bid, number, " USDT")}`);
    field("shadow-rows").replaceChildren(...durations.map(minutes => {
      const row = rowFor(minutes);
      const result = item.results?.find(r => r.hold_minutes === minutes);
      for (const key of ["fixed", "sma", "adaptive"]) showOutcome(row.insertCell(), result?.[key]);
      return row;
    }));
  }

  function renderShadow() {
    const { total, entered, rows } = report.shadow;
    field("count").textContent = format(total);
    field("empty").hidden = rows.length > 0;
    field("history").hidden = !rows.length;
    if (!rows.length) return;
    field("stats").textContent = `${format(entered)} dari ${format(total)} sinyal dapat disimulasikan`
      + (total > rows.length ? ` · ${rows.length} sinyal terbaru` : "");
    const previous = picker.selectedIndex > 0 ? picker.value : null;
    picker.replaceChildren(...rows.map(item => new Option(format(Number(item.signal_ms) + 1, dates), item.signal_ms)));
    if (previous && rows.some(item => String(item.signal_ms) === previous)) picker.value = previous;
    renderScenario();
  }

  function render(data) {
    report = data;
    field("report").hidden = !report;
    field("period").textContent = report ? `${format(report.started_ms, dates)} – ${format(report.ends_ms, dates)} WIB` : "";
    status.dataset.state = ["complete", "running"].includes(report?.status) ? "ready" : "waiting";
    const messages = [statuses[report?.status] ?? "Menunggu laporan pertama."];
    if (report?.last_observed_ms) messages.push(`${format(report.quote_samples)} kutipan`, `Terakhir ${format(report.last_observed_ms, dates)} WIB`);
    if (report?.missing_context_samples) messages.push(`${format(report.missing_context_samples)} tanpa candle lengkap`);
    if (report?.quote_gaps) messages.push(`${format(report.quote_gaps)} jeda kutipan`);
    status.textContent = messages.join(" · ");
    if (!report) return;
    const { model, arms } = report;
    const baseline = arms.find(a => a.baseline);
    pnl(field("control"), baseline?.buys > 0 ? baseline.net_usdt : null, " USDT");
    field("signals").textContent = `${format(report.buy_signals)} sinyal BUY · ${arms.filter(a => a.buys > 0).length} dari ${arms.length} strategi membeli`;
    field("limits").textContent = `${format(report.order_limit_usdt)} USDT per BUY · Maks. ${format(report.max_daily_buys)} BUY/hari WIB`;
    field("risk").textContent = `Ambang rugi ${format(report.max_daily_loss_usdt)} USDT/hari · Stop-loss ${format(report.stop_loss_pct, percent, "%")} · Biaya ${bps(report.fee_bps)} per sisi. Estimasi slippage ${bps(report.slippage_bps)} per sisi hanya untuk menyaring BUY.`;
    field("model").textContent = `Data latih sebelum ${format(model.cutoff_ms, dates)} WIB · ${format(model.samples)} sampel untuk 15–120 menit dan ${format(model.long_samples)} untuk 180–240 menit.`;
    if (model.status === "insufficient_samples" || model.long_status === "insufficient_samples") {
      field("model").textContent += " Durasi dengan sampel terbatas belum menerima BUY berbasis AI.";
    }
    renderArms();
    renderShadow();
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
      const response = await fetch("/api/research/exit-trial", { cache: "no-store", signal });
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

  for (const view of ["sell", "shadow"]) {
    field(`mode-${view}`).addEventListener("click", () => {
      for (const mode of ["sell", "shadow"]) {
        field(mode).hidden = mode !== view;
        field(`mode-${mode}`).setAttribute("aria-pressed", String(view === mode));
      }
    });
  }
  filter.addEventListener("change", renderArms);
  metric.addEventListener("change", renderArms);
  picker.addEventListener("change", renderScenario);
  field("refresh").addEventListener("click", load);
  tab.addEventListener("dashboard:tab-activated", updateVisibility);
  tab.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

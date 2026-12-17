(() => {
  "use strict";

  const panel = document.getElementById("evaluation-view");
  const section = document.getElementById("full-scanner");
  const field = name => document.getElementById("full-scanner-" + name);
  const text = (name, value) => { field(name).textContent = value; };
  const refresh = field("refresh");
  const status = field("status");
  const labels = { full: "Semua USDT", eight: "8 koin" };
  const states = {
    scheduled: "Menunggu awal uji", waiting: "Menunggu data pasar",
    running: "Pemindaian aktif", partial: "Cakupan belum lengkap",
    stale: "Pembaruan terlambat", finished: "Uji selesai",
  };
  const amount = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 4 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 5, signDisplay: "exceptZero" });
  const volume = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 0 });
  const time = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
  });
  const valid = value => value != null && value !== "" && Number.isFinite(Number(value));
  const fmt = (value, format = amount, unit = "") => valid(value) ? format.format(Number(value)) + unit : "—";
  const date = ms => fmt(ms, time);
  const percent = bps => valid(bps) ? fmt(bps / 100, amount, "%") : "—";
  let request;
  let timer;

  function pnl(node, value, unit = "") {
    node.classList.add("pnl-value");
    node.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "flat";
    node.textContent = fmt(value, signed, unit);
  }

  function rowWithTitle(label) {
    const row = document.createElement("tr");
    const title = document.createElement("th");
    title.scope = "row";
    title.textContent = label;
    row.append(title);
    return row;
  }

  function cell(row, value, style = "", label = "") {
    const td = row.insertCell();
    td.className = style;
    td.textContent = value;
    if (label) td.dataset.label = label;
    return td;
  }

  function compare(report) {
    const { full, eight } = report.arms;
    const traded = full.buys || eight.buys;
    for (const [name, arm] of Object.entries({ full, eight })) {
      pnl(field(name + "-net"), traded ? arm.net_usdt : null, " USDT");
      const orders = arm.buys ? `${fmt(arm.buys)} BUY · ${fmt(arm.sells)} SELL` : "Belum ada BUY";
      text(name + "-orders", arm.open_market ? orders + " · " + arm.open_market : orders);
    }
    pnl(field("delta"), traded ? report.delta_net_usdt : null, " USDT");
    text("delta-note", !traded ? "Kedua strategi belum bertransaksi"
      : report.delta_net_usdt == null ? "Data pembanding belum lengkap" : "Semua USDT dikurangi 8 koin");
    text("risk", `Tiap portofolio memakai ${fmt(report.order_limit_usdt)} USDT per BUY, maksimal ${fmt(report.max_daily_buys)} BUY dan ambang rugi ${fmt(report.max_daily_loss_usdt)} USDT per hari WIB. Satu posisi sekaligus, maksimal 15 menit jika volume bid mencukupi.`);
    text("fee", percent(report.fee_bps) + " per sisi");
    text("basis", "Kedua scanner mulai bersamaan dengan portofolio terpisah. Simulasi membeli pada ask dan menjual pada bid. Neto mencakup biaya dan nilai sisa aset pada bid. Drawdown diukur dari puncak ekuitas."
      + (report.quote_samples ? ` Kedua scanner memiliki data pembanding pada ${fmt(report.paired_samples)} dari ${fmt(report.quote_samples)} pengamatan.` : ""));
    const metrics = [
      ["Realisasi (USDT)", "realized_usdt"], ["Biaya (USDT)", "fees_usdt"], ["Drawdown maks.", "drawdown_pct"],
      ["Sinyal BUY", "buy_signals"], ["BUY dilewati", "skipped_buys"], ["BUY hari ini", "daily_buys"],
      ["Hari kena batas rugi", "daily_loss_halts"], ["Posisi", "open_market"],
    ];
    field("comparison").replaceChildren(...metrics.map(([label, key]) => {
      const row = rowWithTitle(label);
      for (const arm of [full, eight]) {
        const td = cell(row, "—", "number");
        if (!report.last_observed_ms) continue;
        if (key === "realized_usdt") pnl(td, arm.sells ? arm[key] : null);
        else if (key === "open_market") td.textContent = arm.open_market ?? "Kosong";
        else td.textContent = fmt(arm[key], amount, key === "drawdown_pct" ? "%" : "");
      }
      return row;
    }));
  }

  function coverage(data, stale) {
    const { total, eligible, tickers, shortlisted, ready, eight_ready: control } = data;
    text("source", data.ticker_ms ? "Harga pasar · " + date(data.ticker_ms) + " WIB" : "");
    text("total", fmt(total));
    text("eligible", fmt(eligible));
    text("tickers", fmt(tickers));
    text("shortlisted", fmt(shortlisted));
    text("ready", fmt(ready));
    text("eight-ready", fmt(control) + " / 8");
    const partial = valid(tickers) && tickers < total;
    const pending = valid(ready) && ready < shortlisted;
    field("tickers").dataset.partial = String(partial);
    field("ready").dataset.partial = String(pending);
    field("eight-ready").dataset.partial = String(valid(control) && control < 8);
    const notes = [];
    if (stale) notes.push("Angka cakupan berasal dari pemindaian terakhir.");
    if (data.reason) notes.push(data.reason);
    if (partial) notes.push(fmt(total - tickers) + " pasangan belum punya data harga dan volume yang valid.");
    if (pending) notes.push(fmt(shortlisted - ready) + " kandidat masih menunggu data untuk penilaian AI.");
    text("note", notes.join(" "));
    const times = [];
    if (data.universe_ms) times.push("Daftar pasangan diperbarui " + date(data.universe_ms) + " WIB.");
    if (data.cutoff_ms) times.push("Batas data pelatihan " + date(data.cutoff_ms) + " WIB. Kedua portofolio berbagi model untuk 8 koin acuan. Koin tambahan memakai hingga 1.000 candle 5 menit sebelum batas yang sama.");
    text("cutoff", times.join(" "));
  }

  function ranked(markets) {
    field("candidates").hidden = !markets.length;
    const hasVolume = markets.some(item => valid(item.volume_24h_usdt));
    field("volume").hidden = !hasVolume;
    field("rows").replaceChildren(...markets.map((item, index) => {
      const row = rowWithTitle(`${index + 1}. ${item.market.split("/")[0]}`);
      if (valid(item.change_24h_pct)) {
        const change = document.createElement("small");
        change.className = "subtle";
        change.textContent = fmt(item.change_24h_pct, signed, "%") + " · 24 jam";
        row.firstChild.append(change);
      }
      cell(row, item.signal ?? "—").dataset.admitted = String(Boolean(item.admitted));
      pnl(cell(row, "", "number", "Neto (USDT)"), item.estimated_net_usdt);
      const chance = valid(item.probability) ? fmt(item.probability * 100, amount, "%") : "—";
      cell(row, chance, "number", "Peluang untung");
      cell(row, item.reason || "Menunggu data", "reason-cell");
      cell(row, percent(item.spread_bps), "number", "Spread");
      if (hasVolume) cell(row, fmt(item.volume_24h_usdt, volume), "number", "Volume 24 jam (USDT)");
      return row;
    }));
  }

  function history(events) {
    const last = events[0];
    text("latest", last
      ? `${labels[last.arm]} · ${last.action} ${last.market} · ${date(last.observed_ms)} WIB`
      : "Belum ada keputusan");
    field("history").hidden = !last;
    field("decisions").replaceChildren(...events.map(item => {
      const row = document.createElement("tr");
      cell(row, date(item.observed_ms));
      cell(row, labels[item.arm]);
      cell(row, item.market);
      cell(row, item.action);
      pnl(cell(row, "", "number"), item.realized_usdt);
      cell(row, item.reason || "—", "reason-cell");
      return row;
    }));
  }

  function horizons(data) {
    field("horizons").hidden = !data;
    if (!data) return;
    const { candidate, baseline } = data.arms;
    const stats = data.coverage;
    text("horizon-time", date(data.started_ms) + " – " + date(data.ends_ms) + " WIB");
    text("horizon-status", `${states[data.status] ?? "Menunggu data"} · Model empat durasi siap untuk ${fmt(stats.horizon_ready)} dari ${fmt(stats.shortlisted)} kandidat · Diperbarui ${date(data.last_observed_ms)} WIB`);
    field("horizon-comparison").replaceChildren(...[candidate, baseline].map((arm, index) => {
      const row = rowWithTitle(index ? "Acuan 15 menit" : "Multi-Horizon");
      cell(row, fmt(arm.buys), "number");
      cell(row, fmt(arm.sells), "number");
      pnl(cell(row, "", "number"), arm.buys ? arm.net_usdt : null);
      pnl(cell(row, "", "number"), arm.sells ? arm.realized_usdt : null);
      cell(row, fmt(arm.drawdown_pct, amount, "%"), "number");
      cell(row, arm.open_market ? arm.open_market + (arm.recovery ? " · Recovery" : " · " + arm.hold_minutes + " m") : "Kosong");
      return row;
    }));
    const diff = candidate.buys || baseline.buys ? fmt(data.delta_net_usdt, signed, " USDT") : "Belum ada BUY";
    text("horizon-counts", `Selisih neto dengan acuan · ${diff} · ${candidate.resized_buys} BUY diperkecil · ${candidate.recoveries} Adaptive Recovery`);
    const signals = data.decisions.filter(d => d.arm === "candidate" && ["SKIP", "BUY"].includes(d.action));
    const history = signals.map(d => {
      const row = rowWithTitle(date(d.observed_ms));
      cell(row, d.market);
      for (const minutes of [15, 30, 60, 120]) {
        const value = d.forecasts?.find(f => f.minutes === minutes)?.estimated_net_usdt;
        pnl(cell(row, "", "number"), value);
      }
      cell(row, fmt(d.order_limit_usdt, amount, " USDT"));
      cell(row, (d.action === "BUY" ? "BUY · " : "Dilewati · ") + d.reason, "reason-cell");
      return row;
    });
    if (!history.length) {
      const row = document.createElement("tr");
      cell(row, "Menunggu sinyal BUY baru.").colSpan = 8;
      history.push(row);
    }
    field("horizon-history").replaceChildren(...history);
  }

  function render(report) {
    field("report").hidden = !report;
    status.dataset.state = ["running", "finished"].includes(report?.status) ? "ready" : "waiting";
    status.textContent = states[report?.status] ?? "Menunggu laporan Full Market Scanner.";
    if (!report) {
      text("period", "Semua pasangan USDT Tokocrypto dibandingkan dengan scanner 8 koin");
      return;
    }
    text("period", `Semua USDT vs 8 koin · ${date(report.started_ms)} – ${date(report.ends_ms)} WIB`);
    if (report.last_observed_ms) status.textContent += " · Terakhir " + date(report.last_observed_ms) + " WIB";
    horizons(report.horizons);
    compare(report);
    coverage(report.coverage ?? {}, report.status === "stale");
    ranked(["partial", "running"].includes(report.status) ? report.markets ?? [] : []);
    history(report.decisions ?? []);
  }

  function active() {
    return !panel.hidden && document.visibilityState !== "hidden";
  }

  async function load() {
    if (!active() || request) return;
    window.clearTimeout(timer);
    const controller = new AbortController();
    request = controller;
    refresh.disabled = true;
    section.setAttribute("aria-busy", "true");
    let finished = false;
    try {
      const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(12000)]);
      const response = await fetch("/api/research/full-scanner", { cache: "no-store", signal });
      if (controller.signal.aborted) return;
      if (response.status === 401) {
        window.location.replace("/login");
        return;
      }
      if (!response.ok) throw new Error("HTTP " + response.status);
      const report = await response.json();
      if (controller.signal.aborted) return;
      render(report);
      finished = report?.status === "finished";
    } catch {
      if (controller.signal.aborted) return;
      field("report").hidden = true;
      status.dataset.state = "offline";
      status.textContent = "Full Market Scanner gagal dimuat. Coba segarkan.";
    } finally {
      if (request === controller) {
        request = null;
        refresh.disabled = false;
        section.setAttribute("aria-busy", "false");
        if (active() && !finished) timer = window.setTimeout(load, 30000);
      }
    }
  }

  function updateVisibility() {
    if (active()) return load();
    window.clearTimeout(timer);
    request?.abort();
    request = null;
    refresh.disabled = false;
    section.setAttribute("aria-busy", "false");
    field("report").hidden = true;
  }

  refresh.addEventListener("click", load);
  panel.addEventListener("dashboard:tab-activated", updateVisibility);
  panel.addEventListener("dashboard:tab-deactivated", updateVisibility);
  document.addEventListener("visibilitychange", updateVisibility);
  updateVisibility();
})();

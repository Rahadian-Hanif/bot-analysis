(() => {
  "use strict";

  const panel = document.getElementById("live-trading-view");
  const root = document.getElementById("live-diagnostics");
  const strategy = document.getElementById("trading-strategy-link");
  if (!panel || !root || !strategy) return;

  const el = name => document.getElementById("diag-" + name);
  const durations = [15, 30, 60, 120, 180, 240];
  const number = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 5 });
  const price = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 12 });
  const rate = new Intl.NumberFormat("id-ID", { style: "percent", maximumFractionDigits: 5 });
  const clock = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit"
  });
  const numeric = v => (typeof v === "number" || (typeof v === "string" && v.trim())) && Number.isFinite(Number(v));
  const fmt = (v, format = number) => numeric(v) ? format.format(v) : "—";
  const stamp = ms => Number.isFinite(ms) && ms > 0 ? clock.format(ms) : "—";
  const list = values => Array.isArray(values) ? values : [];
  const at = (values, minutes) => list(values).find(row => row.minutes === minutes);
  const scored = h => numeric(h.wins) && numeric(h.estimated_net_usdt) && numeric(h.median_net_usdt);
  let snapshot;
  let rejected = false;
  let selected = ["", ""];

  function node(tag, text, className) {
    const item = document.createElement(tag);
    item.textContent = text ?? "";
    if (className) item.className = className;
    return item;
  }

  function pnl(value) {
    const valid = numeric(value);
    const sign = valid && Number(value) > 0 ? "+" : "";
    const tiny = valid && Math.abs(value) < .00001 && Number(value) !== 0;
    const text = tiny ? (value < 0 ? "−" : "+") + price.format(Math.abs(value)) : sign + fmt(value);
    const item = node("span", text, "pnl-value");
    if (valid) item.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "flat";
    return item;
  }

  function cell(label, value, className) {
    const field = node("div", "", className);
    if (label) field.append(node("small", label, "diag-label"));
    field.append(value);
    return field;
  }

  function resultCell(result) {
    const measured = result?.status === "measured" && numeric(result.net_usdt);
    const pending = result?.status === "pending";
    const value = measured ? pnl(result.net_usdt) : pending ? "Menunggu" : "Tanpa data";
    const field = cell("Jika ditahan", value, "diag-result");
    if (measured) field.append(node("small", "Bid " + fmt(result.bid, price) + " · " + stamp(result.observed_ms)));
    else if (pending && result.due_ms) field.append(node("small", stamp(result.due_ms) + " WIB"));
    else if (result?.reason) field.append(node("small", result.reason));
    return field;
  }

  function horizonRow(item, minutes) {
    const h = at(item.horizons, minutes);
    const row = node("li");
    const verdict = h?.live_reason || item.reason || "Data filter belum tersedia.";
    const decision = cell("Filter scanner", h?.live_admitted ? "Lolos · " + verdict : verdict);
    decision.dataset.passed = String(h?.live_admitted === true);
    row.append(node("strong", minutes + " mnt"), decision, cell("Estimasi live", pnl(h?.live_estimate_usdt)));
    if (h && scored(h)) {
      const score = cell("Untung / 25", h.wins + " / 25");
      score.dataset.passed = String(h.confident === true);
      score.append(node("small", h.confident ? "Lolos AI" : "Tertahan"));
      row.append(score, cell("Median AI", pnl(h.median_net_usdt)), cell("Neto AI", pnl(h.estimated_net_usdt)));
    } else {
      row.append(cell("Skor AI", h?.score_reason || "Skor belum tersedia.", "diag-unscored"));
    }
    if (rejected) row.append(resultCell(at(item.results, minutes)));
    return row;
  }

  const key = item => rejected ? item.market + "|" + item.signal_ms : item.market;

  function matches(item) {
    switch (el("filter").value) {
      case "buy": return item.signal === "BUY";
      case "confident": return list(item.horizons).some(h => h.confident === true);
      case "missing": return !list(item.horizons).some(scored);
      case "measured": return list(item.results).some(r => r.status === "measured");
      case "profit": return list(item.results).some(r => r.status === "measured" && r.net_usdt > 0);
      default: return true;
    }
  }

  function renderList() {
    if (!snapshot) return;
    const all = list(rejected ? snapshot.rejected : snapshot.candidates);
    const items = all.filter(matches);
    const pair = el("pair");
    const options = items.map(item => {
      const tag = rejected ? stamp(item.observed_ms) : item.signal;
      const scores = list(item.horizons).filter(scored);
      const count = scores.length ? Math.max(...scores.map(h => h.wins)) + "/25 terbaik" : "Tanpa skor";
      return new Option([item.market, tag, item.trigger, count].filter(Boolean).join(" · "), key(item));
    });
    if (!options.length) options.push(new Option("Belum ada pasangan", ""));
    if (pair.options.length !== options.length ||
        options.some((opt, i) => pair.options[i].value !== opt.value || pair.options[i].text !== opt.text)) {
      pair.replaceChildren(...options);
    }
    pair.disabled = !items.length;
    const scope = rejected ? "Riwayat terbaru · " : "Kandidat scanner · ";
    el("scope").textContent = !all.length
      ? rejected ? "Menunggu BUY yang dikonfirmasi ditolak sejak awal pemantauan." : "Belum ada kandidat untuk dinilai."
      : !items.length ? "Filter ini belum memiliki hasil." : scope + items.length + " dari " + all.length + " · Waktu dalam WIB";
    el("detail").hidden = !items.length;
    if (!items.length) return;
    const item = items.find(v => key(v) === selected[+rejected]) ?? items[0];
    pair.value = key(item);
    selected[+rejected] = pair.value;
    el("market").textContent = [item.market, item.trigger].filter(Boolean).join(" · ");
    el("verdict").textContent = rejected ? "BUY ditolak" : item.admitted ? "Lolos scanner"
      : item.signal === "BUY" ? "BUY tertahan" : item.signal || "Menunggu data";
    el("verdict").dataset.passed = String(item.admitted === true);
    el("observed").textContent = "Diamati " + stamp(item.observed_ms) + " WIB";
    el("reason").textContent = item.reason ?? "";
    el("prices").textContent = [
      "Batas BUY " + fmt(item.order_limit_usdt) + " USDT",
      "Ask " + fmt(item.ask, price) + " (volume " + fmt(item.ask_volume_usdt) + " USDT)",
      "Bid " + fmt(item.bid, price) + " (volume " + fmt(item.bid_volume_usdt) + " USDT)"
    ].join(" · ");
    el("grid").dataset.tracked = String(rejected);
    el("outcome").hidden = !rejected;
    el("horizons").replaceChildren(...durations.map(m => horizonRow(item, m)));
  }

  function switchSource(history) {
    rejected = history;
    el("current").setAttribute("aria-pressed", String(!history));
    el("history").setAttribute("aria-pressed", String(history));
    el("filter").value = "all";
    for (const option of el("filter").options) {
      option.hidden = history ? option.value === "buy" : ["measured", "profit"].includes(option.value);
    }
    renderList();
  }

  function summaryCard(minutes) {
    const data = at(snapshot.summary, minutes);
    const card = node("li");
    card.append(node("strong", minutes + " menit"), pnl(data?.median_net_usdt));
    if (data?.measured > 0) {
      card.append(node("small", data.profitable + " untung dari " + data.measured),
        node("small", data.breakeven + " impas atau lebih"));
    } else {
      card.append(node("small", "Belum terukur"));
    }
    if (data?.pending) card.append(node("small", data.pending + " menunggu"));
    if (data?.missing) card.append(node("small", data.missing + " tanpa data"));
    return card;
  }

  function comparisonRow(label, example, median, note) {
    const row = node("tr");
    const heading = node("th", label);
    heading.scope = "row";
    if (note) heading.append(node("small", note));
    row.append(heading);
    for (const value of [example, median]) {
      const td = node("td");
      td.append(value);
      row.append(td);
    }
    return row;
  }

  function renderExample(cohort) {
    el("example-table").hidden = !cohort;
    if (!cohort) {
      el("example-info").textContent = "Belum ada sampel awal yang lengkap untuk dibandingkan.";
      return;
    }
    const count = fmt(cohort.losses);
    el("example-coin").textContent = cohort.market;
    el("example-losses").textContent = "Median " + count + " rugi";
    el("example-info").textContent = [stamp(cohort.observed_ms) + " WIB", cohort.trigger,
      fmt(cohort.same_trigger) + " dari " + count + " sinyal rugi memakai pemicu yang sama."].filter(Boolean).join(" · ");
    const rows = list(cohort.metrics).map(metric => {
      const digits = Number.isInteger(metric.decimals) ? Math.max(0, Math.min(12, metric.decimals)) : 5;
      const format = new Intl.NumberFormat("id-ID", { maximumFractionDigits: digits });
      const unit = metric.unit === "/25" ? "dari 25" : metric.unit;
      const label = unit ? metric.label + " (" + unit + ")" : metric.label;
      return comparisonRow(label, fmt(metric.example, format), fmt(metric.median, format),
        metric.count === cohort.losses ? "" : "Data " + fmt(metric.count) + " dari " + count + " rugi");
    });
    el("example-rows").replaceChildren(
      comparisonRow("Neto (USDT)", pnl(cohort.net_usdt), pnl(cohort.loss_median_usdt)), ...rows);
  }

  function forecastRow(item) {
    const result = item.status === "measured" && numeric(item.net_usdt) ? pnl(item.net_usdt)
      : item.status === "pending" ? "Menunggu" : "Tanpa data";
    const row = comparisonRow(item.market, pnl(item.estimate_usdt), result,
      [stamp(item.observed_ms), item.trigger].filter(Boolean).join(" · "));
    const evidence = numeric(item.estimate_usdt)
      ? fmt(item.wins) + "/" + fmt(item.neighbors) + " serupa untung"
      : "Data belum cukup";
    row.cells[1].append(node("small", evidence + " · " + fmt(item.train_size) + " data latih"));
    return row;
  }

  function renderLearning(data) {
    el("learning-grid").hidden = !data;
    el("learning-time").textContent = data?.updated_ms ? "Pembaruan " + stamp(data.updated_ms) + " WIB" : "";
    if (!data) {
      el("learning-summary").textContent = "Menunggu data pembelajaran.";
      return;
    }
    el("learning-summary").textContent = "Simulasi tahan " + fmt(data.minutes) + " menit setelah biaya · " +
      [fmt(data.measured) + " terukur (" + fmt(data.with_candles) + " dengan riwayat candle)",
        fmt(data.wins) + " untung", fmt(data.losses) + " rugi", fmt(data.flat) + " impas",
        fmt(data.pending) + " menunggu", fmt(data.missing) + " tanpa hasil"].join(" · ");
    renderExample(data.cohort);
    const recent = list(data.recent);
    el("forecast-empty").hidden = recent.length > 0;
    el("forecast-table").hidden = !recent.length;
    el("forecast-rows").replaceChildren(...recent.map(forecastRow));
    const comparison = data.evaluation;
    el("forecast-eval").textContent = comparison?.count > 0
      ? "Rata-rata selisih absolut untuk " + fmt(comparison.count) + " prediksi · AI " +
        fmt(comparison.mae_usdt) + " USDT · Acuan rata-rata historis " + fmt(comparison.baseline_mae_usdt) +
        " USDT. Makin kecil makin baik."
      : recent.length ? "Menunggu simulasi selesai untuk mengukur selisih prediksi." : "";
  }

  function renderMomentumStats(name, title, data) {
    const heading = node("th", title);
    heading.scope = "rowgroup";
    heading.colSpan = 3;
    const count = data?.count;
    const summary = count > 0
      ? [fmt(count) + " sinyal terukur", fmt(data.actual_positive) + " untung di simulasi"]
      : ["Belum ada pasangan terukur"];
    if (data?.pending > 0) summary.push(fmt(data.pending) + " menunggu");
    if (data?.missing > 0) summary.push(fmt(data.missing) + " tanpa hasil");
    heading.append(node("small", summary.join(" · ")));
    const row = node("tr", "", "diag-period-row");
    row.append(heading);
    const rows = [row];
    if (count > 0) {
      rows.push(comparisonRow("MAE (USDT)", fmt(data.mae_usdt), fmt(data.old_mae_usdt)),
        comparisonRow("Prediksi untung", fmt(data.positive), fmt(data.old_positive)),
        comparisonRow("Terbukti untung", fmt(data.hits), fmt(data.old_hits), "Dari prediksi untung"));
    }
    el("momentum-" + name).replaceChildren(...rows);
  }

  function renderMomentumReference(ref) {
    el("momentum-reference").hidden = !ref;
    if (!ref) return;
    const short = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 3 });
    const value = (v, unit) => numeric(v) ? fmt(v, short) + unit : "—";
    el("momentum-example").replaceChildren("Contoh historis · " + ref.market + " · " + stamp(ref.observed_ms) +
      " WIB · Volume " + value(ref.volume_growth_ratio, "×") + " candle sebelumnya · Simulasi ",
      pnl(ref.net_usdt), " USDT");
    const values = [
      ["Harga 5 menit", ref.momentum_5_pct, "%"],
      ["Percepatan harga", ref.accel_5_pp, " pp"],
      ["Volume vs median 20 candle", ref.volume_ratio, "×"],
      ["Volume vs candle sebelumnya", ref.volume_growth_ratio, "×"],
      ["Percepatan volume", ref.volume_accel, "×"],
      ["Volume 3 vs 3 candle sebelumnya", ref.volume_3_ratio, "×"]
    ];
    el("momentum-features").replaceChildren(...values.map(([label, v, unit]) => {
      const pair = node("div");
      pair.append(node("dt", label), node("dd", value(v, unit)));
      return pair;
    }));
  }

  function momentumEvidence(item) {
    const evidence = numeric(item.wins) && numeric(item.neighbors)
      ? fmt(item.wins) + "/" + fmt(item.neighbors) + " pembanding untung" : "";
    return [item.similar === true && "Mirip contoh historis", evidence].filter(Boolean).join(" · ");
  }

  function momentumCandidate(item) {
    const card = node("li");
    const promoted = item.admitted === true && item.promoted === true;
    const state = promoted ? "Naik ke prioritas utama" : item.admitted === true ? "Lolos scanner" : "Tertahan";
    const verdict = node("strong", state);
    if (promoted) verdict.className = "diag-highlight";
    card.append(node("strong", item.market), verdict, node("small", [stamp(item.observed_ms) + " WIB",
      item.trigger, momentumEvidence(item)].filter(Boolean).join(" · ")));
    if (numeric(item.estimate_usdt)) card.append("Estimasi 15 menit ", pnl(item.estimate_usdt), " USDT");
    return card;
  }

  function momentumRow(item) {
    const row = comparisonRow(item.market, pnl(item.estimate_usdt), pnl(item.old_usdt),
      [stamp(item.observed_ms), item.replay ? "Uji ulang" : "Baru", momentumEvidence(item)].filter(Boolean).join(" · "));
    if (item.similar === true) row.cells[0].className = "diag-highlight";
    const result = node("td");
    result.append(item.status === "measured" && numeric(item.net_usdt) ? pnl(item.net_usdt)
      : item.status === "pending" ? "Menunggu" : "Tanpa data");
    row.append(result);
    return row;
  }

  function momentumUnavailable() {
    el("momentum-active").replaceChildren();
    el("momentum-scan").textContent = "Data kandidat BUY terkini belum tersedia.";
  }

  function renderMomentum(data, running) {
    el("momentum-data").hidden = !data;
    el("momentum-time").textContent = data?.updated_ms ? "Pembaruan " + stamp(data.updated_ms) + " WIB" : "";
    el("momentum-mode").textContent = !data ? "Menunggu data model." : [
      data.mode_label, fmt(data.trained) + " data latih", fmt(data.profitable) + " untung"
    ].filter(Boolean).join(" · ");
    if (!data) return;
    if (running) {
      const active = list(data.active);
      el("momentum-scan").textContent = active.length
        ? "Kandidat BUY pada pemindaian terakhir masih perlu verifikasi sebelum order."
        : "Kandidat BUY muncul selama 60 detik setelah candle ditutup.";
      el("momentum-active").replaceChildren(...active.map(momentumCandidate));
    } else {
      momentumUnavailable();
    }
    renderMomentumReference(data.reference);
    renderMomentumStats("forward", "Sejak aktivasi", data.forward);
    renderMomentumStats("replay", "Uji ulang historis", data.replay);
    const recent = list(data.recent);
    el("momentum-recent").hidden = !recent.length;
    el("momentum-empty").hidden = recent.length > 0;
    el("momentum-rows").replaceChildren(...recent.map(momentumRow));
  }

  function setStatus(label, state) {
    el("status").textContent = label;
    el("status").dataset.state = state;
  }

  function render(data) {
    snapshot = data;
    const states = {
      running: ["Pemantauan aktif", "ready"], stale: ["Data terlambat", "waiting"],
      waiting: ["Menunggu pengamatan", "waiting"], finished: ["Periode selesai", "waiting"]
    };
    setStatus(...(states[data.status] ?? ["Data belum tersedia", "offline"]));
    el("data").hidden = data.status === "unavailable" && !data.observed_ms;
    el("period").textContent = [
      data.started_ms && "Sejak " + stamp(data.started_ms),
      data.observed_ms && "Pembaruan " + stamp(data.observed_ms),
      data.ends_ms && "Akhir periode " + stamp(data.ends_ms),
      "WIB"
    ].filter(Boolean).join(" · ");
    el("count").textContent = fmt(data.rejected_count) + " ditolak · " + fmt(data.pending_count) + " masih menunggu";
    el("summary").replaceChildren(...durations.map(summaryCard));
    el("cost").textContent = "Biaya " + fmt(data.fee_rate, rate) + " dan slippage " +
      fmt(data.slippage, rate) + " per sisi. BUY ditolak dicatat setelah jendela 60 detik berakhir. Hanya data terukur sejak awal pemantauan yang dihitung.";
    el("current").textContent = "Kandidat (" + list(data.candidates).length + ")";
    el("history").textContent = "BUY ditolak (" + list(data.rejected).length + ")";
    renderList();
    renderLearning(data.learning);
    renderMomentum(data.momentum, data.status === "running");
  }

  // Observe the existing multi-coin control so the report cannot wake up on a BTC-only dashboard.
  let timer;
  let request;
  let next = 0;
  const active = () => !panel.hidden && !strategy.hidden && document.visibilityState !== "hidden";

  function schedule() {
    window.clearTimeout(timer);
    if (active() && !request) timer = window.setTimeout(refresh, Math.max(0, next - Date.now()));
  }

  async function refresh() {
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    next = Date.now() + 15000;
    try {
      const response = await fetch("/api/trading/live/diagnostics", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)])
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) return window.location.replace("/login");
      if (!response.ok) throw new Error("Diagnostics unavailable");
      const data = await response.json();
      if (!controller.signal.aborted && active()) render(data);
    } catch {
      if (!controller.signal.aborted) {
        momentumUnavailable();
        setStatus(snapshot ? "Pembaruan gagal · Data terakhir" : "Pemantauan belum tersedia", "offline");
      }
    } finally {
      request = null;
      schedule();
    }
  }

  function visibility() {
    root.hidden = el("link").hidden = strategy.hidden;
    if (!active()) request?.abort();
    schedule();
  }

  el("current").addEventListener("click", () => switchSource(false));
  el("history").addEventListener("click", () => switchSource(true));
  el("filter").addEventListener("change", renderList);
  el("pair").addEventListener("change", event => {
    selected[+rejected] = event.target.value;
    renderList();
  });
  panel.addEventListener("dashboard:tab-activated", visibility);
  panel.addEventListener("dashboard:tab-deactivated", visibility);
  new MutationObserver(visibility).observe(strategy, { attributes: true, attributeFilter: ["hidden"] });
  document.addEventListener("visibilitychange", visibility);
  visibility();
})();

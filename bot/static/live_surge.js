(() => {
  "use strict";

  const panel = document.getElementById("live-trading-view");
  const strategy = document.getElementById("trading-strategy-link");
  const root = document.getElementById("live-surge");
  if (!panel || !strategy || !root) return;

  const el = id => document.getElementById("live-surge-" + id);
  const text = (id, value) => { el(id).textContent = value; };
  const node = (tag, value) => {
    const element = document.createElement(tag);
    element.textContent = value;
    return element;
  };
  const join = (...parts) => parts.filter(Boolean).join(" · ");
  const money = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 6, signDisplay: "exceptZero" });
  const number = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 3 });
  const clock = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit"
  });
  const valid = v => (typeof v === "number" || typeof v === "string" && v.trim() !== "") && Number.isFinite(Number(v));
  const fmt = (v, unit = "") => valid(v) ? number.format(v) + unit : "—";
  const time = ms => valid(ms) && ms > 0 && ms < 8.64e15 ? clock.format(Number(ms)) + " WIB" : "";
  const pnl = (target, amount, fallback = "—") => {
    target.className = "pnl-value";
    target.dataset.pnl = amount > 0 ? "gain" : amount < 0 ? "loss" : "flat";
    target.textContent = valid(amount) ? money.format(amount) + " USDT" : fallback;
  };
  const features = row => join(
    "5 mnt " + fmt(row.momentum_5_pct, "%"), "15 mnt " + fmt(row.momentum_15_pct, "%"),
    "Percepatan " + fmt(row.accel_5_pp, " pp"), "Volume 5 mnt " + fmt(row.volume_ratio, "×"),
    "Volume 15 mnt " + fmt(row.volume_3_ratio, "×"), "Spread " + fmt(row.spread_pct, "%")
  );

  function renderReference(row) {
    el("reference").hidden = !row;
    if (!row) return;
    text("example", join(row.market, "Contoh historis", time(row.observed_ms)));
    text("features", join(features(row), row.reason));
    pnl(el("reference-net"), row.net_usdt);
  }

  function renderSummary(data) {
    const stats = data.summary || {};
    text("period", join(data.started_ms && "Sejak " + time(data.started_ms), fmt(data.trained) + " contoh lonjakan"));
    text("summary", join(fmt(stats.detected) + " terdeteksi", fmt(stats.admitted) + " lolos scanner",
      fmt(stats.promoted) + " diprioritaskan"));
    text("outcomes", join(fmt(stats.wins) + " dari " + fmt(stats.measured) + " simulasi untung",
      stats.pending > 0 && fmt(stats.pending) + " menunggu", stats.missing > 0 && fmt(stats.missing) + " tanpa data"));
    pnl(el("median"), stats.median_net_usdt, "Belum terukur");
  }

  function signal(row) {
    const item = document.createElement("li");
    const description = document.createElement("div");
    const result = document.createElement("div");
    const verdict = row.promoted ? "Diprioritaskan" : row.admitted ? "Lolos scanner" : "Ditolak scanner";
    const heading = node("strong", join(row.market, verdict));
    if (row.promoted) heading.className = "surge-priority";
    const matches = row.neighbors > 0 && valid(row.wins) ? fmt(row.wins) + "/" + fmt(row.neighbors) + " pembanding untung" : "";
    const limited = valid(row.neighbors) && Number(row.neighbors) < 25;
    description.append(heading, node("small", join(time(row.observed_ms), row.trigger)),
      node("p", features(row)), node("small", join(!row.admitted && row.reason, row.model_reason)));
    const prediction = node("span", "");
    pnl(prediction, row.estimate_usdt);
    result.append(node("small", "Estimasi AI untuk " + fmt(row.limit_usdt, " USDT")), prediction,
      node("small", join(matches, limited && "Kurang dari 25 pembanding", row.qualified && "Memenuhi kriteria model")));
    if (!row.admitted) {
      const outcome = node("span", "");
      pnl(outcome, row.net_usdt, row.status === "missing" ? "Data tidak tersedia" : "Menunggu hasil");
      result.append(node("small", "Simulasi 15 menit"), outcome);
    }
    item.append(description, result);
    return item;
  }

  function status(message, state) {
    text("status", message);
    el("status").dataset.state = state;
  }

  function render(data) {
    const fresh = data?.status === "running";
    const enabled = data?.mode === "priority";
    const available = fresh || data?.status === "stale";
    el("data").hidden = !available;
    text("time", data?.observed_ms ? "Pembaruan " + time(data.observed_ms) : "");
    if (!available) {
      if (data?.status === "off") return status("Detektor nonaktif", "waiting");
      if (data?.status === "waiting") return status("Menunggu data", "waiting");
      return status("Data tidak tersedia", "offline");
    }
    if (!fresh) status("Data terlambat", "waiting");
    else if (!enabled) status("Prioritas nonaktif", "waiting");
    else status("Prioritas live aktif", "ready");
    text("policy", enabled
      ? "Hanya BUY yang lolos scanner bisa naik urutan. Syarat tambahan untuk prioritas adalah minimal 15 dari 25 pembanding untung, estimasi dan median bersih positif serta spread maksimal 0,20%. Worker tetap memeriksa risiko sebelum mengirim order."
      : "AI hanya memantau lonjakan harga dan volume.");
    const active = fresh && Array.isArray(data.active) ? data.active : [];
    text("empty", fresh ? "Belum ada lonjakan pada sinyal BUY terkini." : "Menunggu data scanner terbaru.");
    el("empty").hidden = active.length > 0;
    el("active").hidden = active.length === 0;
    el("active").replaceChildren(...active.map(signal));
    renderSummary(data);
    renderReference(data.reference);
    const recent = Array.isArray(data.recent) ? data.recent : [];
    el("history").hidden = recent.length === 0;
    el("recent").replaceChildren(...recent.map(signal));
  }

  let timer;
  let request;
  const visible = () => !panel.hidden && !strategy.hidden && !document.hidden;

  async function refresh() {
    if (!visible() || request) return;
    const controller = new AbortController();
    request = controller;
    try {
      const response = await fetch("/api/trading/live/surge", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)])
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) return window.location.replace("/login");
      if (!response.ok) throw new Error("Surge report unavailable");
      const data = await response.json();
      if (!controller.signal.aborted && visible()) render(data);
    } catch {
      if (!controller.signal.aborted && visible()) render(null);
    } finally {
      request = null;
      if (visible()) timer = window.setTimeout(refresh, controller.signal.aborted ? 0 : 10000);
    }
  }

  function visibility() {
    root.hidden = el("link").hidden = strategy.hidden;
    window.clearTimeout(timer);
    if (!visible()) {
      request?.abort();
      el("data").hidden = true;
      text("time", "");
      status("Memuat status", "waiting");
    } else if (!request) {
      refresh();
    }
  }
  panel.addEventListener("dashboard:tab-activated", visibility);
  panel.addEventListener("dashboard:tab-deactivated", visibility);
  new MutationObserver(visibility).observe(strategy, { attributes: true, attributeFilter: ["hidden"] });
  document.addEventListener("visibilitychange", visibility);
  visibility();
})();

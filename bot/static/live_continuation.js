(() => {
  "use strict";

  const panel = document.getElementById("live-trading-view");
  const strategy = document.getElementById("trading-strategy-link");
  const root = document.getElementById("live-continuation");
  if (!panel || !strategy || !root) return;

  const el = id => document.getElementById("live-continuation-" + id);
  const node = (tag, value, style = "") => {
    const item = document.createElement(tag);
    item.textContent = value;
    item.className = style;
    return item;
  };
  const number = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 3 });
  const net = new Intl.NumberFormat("id-ID", { signDisplay: "exceptZero", maximumFractionDigits: 5 });
  const clock = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit"
  });
  const fmt = (n, unit = "") => Number.isFinite(n) ? number.format(n) + unit : "—";
  const time = ms => Number.isSafeInteger(ms) && ms > 0 && ms < 8.64e15 ? clock.format(ms) + " WIB" : "";
  const join = (...items) => items.filter(Boolean).join(" · ");
  const rows = list => Array.isArray(list) ? list.filter(r => typeof r?.market === "string") : [];
  const expiry = row => row.signal_ms + 1 + 60000;

  function prediction(row, minutes) {
    const h = Array.isArray(row.horizons) && row.horizons.find(item => item?.minutes === minutes);
    const value = h?.estimated_net_usdt;
    const cell = node("div", "");
    const amount = node("dd", Number.isFinite(value) ? net.format(value) : "—", "pnl-value");
    amount.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "flat";
    const evidence = h?.neighbors > 0 && Number.isFinite(h.wins)
      ? fmt(h.wins) + "/" + fmt(h.neighbors) + " contoh untung" : "Belum cukup data";
    const chosen = row.qualified === true && row.horizon_minutes === minutes;
    cell.append(node("dt", minutes + " mnt" + (chosen ? " · Pilihan AI" : "")), amount,
      node("dd", evidence, "subtle"));
    return cell;
  }

  function signal(row, entry) {
    const item = node("li", "");
    const info = node("div", "");
    const verdict = row.admitted === true
      ? row.promoted === true ? (entry ? "Lolos jalur tambahan" : "Diprioritaskan") : "Lolos scanner"
      : row.admitted === false ? "Belum lolos scanner" : "Dipantau";
    const title = node("strong", join(row.market, verdict));
    if (row.admitted === true) title.className = "continuation-pass";
    info.append(title, node("small", join(time(row.observed_ms), row.qualified && "Memenuhi syarat model")),
      node("p", join("5 mnt " + fmt(row.momentum_5_pct, "%"), "15 mnt " + fmt(row.momentum_15_pct, "%"),
        "Volume " + fmt(row.volume_ratio, "×"), "Spread " + fmt(row.spread_pct, "%"))));
    if (row.reason) info.append(node("small", row.reason));
    const predictions = node("dl", "", "order-preview-values");
    predictions.append(...[30, 60, 120].map(minutes => prediction(row, minutes)));
    item.append(info, predictions);
    return item;
  }

  function status(text, state) {
    el("status").textContent = text;
    el("status").dataset.state = state;
  }

  let expires;
  function render(data) {
    window.clearTimeout(expires);
    const now = Date.now();
    const stamp = time(data?.observed_ms);
    const age = now - data?.observed_ms;
    el("data").hidden = true;
    el("time").textContent = stamp ? "Pemindaian terakhir " + stamp : "";
    if (data?.status === "off") return status("Model nonaktif", "waiting");
    if (data?.status === "finished") return status("Periode selesai", "waiting");
    if (data?.status === "waiting") return status("Menunggu data", "waiting");
    if (data?.status === "stale" || data?.status === "running" && (!stamp || age < -5000 || age >= 25000)) {
      return status("Data terlambat", "waiting");
    }
    if (data?.status !== "running" || !["priority", "entry"].includes(data.mode)) {
      return status("Data tidak tersedia", "offline");
    }
    const active = rows(data.active).filter(row => Number.isSafeInteger(row.signal_ms)
      && row.signal_ms < data.observed_ms && expiry(row) > Math.max(now, data.observed_ms));
    const recent = rows(data.recent);
    const entry = data.mode === "entry";
    status(entry ? "Jalur BUY tambahan aktif" : "Prioritas aktif", "ready");
    el("time").textContent = join(stamp, "Data siap " + fmt(data.ready) + " dari " + fmt(data.total)
      + " pasangan USDT", fmt(data.trained) + " contoh historis");
    el("policy").textContent = (entry
      ? "AI bisa mengusulkan BUY meski estimasi 15 menit negatif."
      : "AI hanya mengurutkan kandidat BUY yang sudah lolos scanner.")
      + " Minimal 15 dari 25 pembanding harus untung. Estimasi, median bersih, dan simulasi SELL harus positif."
      + " Worker memeriksa ulang sinyal dan risiko sebelum mengirim order.";
    el("active").hidden = !active.length;
    el("empty").hidden = active.length > 0;
    el("active").replaceChildren(...active.map(row => signal(row, entry)));
    el("history").hidden = !recent.length;
    el("summary").textContent = "Riwayat prediksi (" + fmt(recent.length) + ")";
    el("recent").replaceChildren(...recent.map(row => signal(row, entry)));
    el("data").hidden = false;
    const next = Math.min(data.observed_ms + 25000, ...active.map(expiry));
    expires = window.setTimeout(() => render(data), next - now);
  }

  let timer;
  let request;
  const visible = () => !panel.hidden && !strategy.hidden && !document.hidden;
  async function refresh() {
    timer = null;
    if (!visible() || request) return;
    const controller = new AbortController();
    request = controller;
    try {
      const response = await fetch("/api/trading/live/continuation", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)])
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) return window.location.replace("/login");
      if (!response.ok) throw new Error("Continuation unavailable");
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
    if (visible()) {
      if (!request && !timer) refresh();
      return;
    }
    request?.abort();
    window.clearTimeout(timer);
    window.clearTimeout(expires);
    timer = null;
    el("data").hidden = true;
    el("time").textContent = "";
    status("Memuat model", "waiting");
  }
  panel.addEventListener("dashboard:tab-activated", visibility);
  panel.addEventListener("dashboard:tab-deactivated", visibility);
  new MutationObserver(visibility).observe(strategy, { attributes: true, attributeFilter: ["hidden"] });
  document.addEventListener("visibilitychange", visibility);
  visibility();
})();

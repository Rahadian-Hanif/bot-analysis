(() => {
  "use strict";

  const panel = document.getElementById("live-trading-view");
  const strategy = document.getElementById("trading-strategy-link");
  const root = document.getElementById("live-radar");
  if (!panel || !strategy || !root) return;
  const field = id => document.getElementById("live-radar-" + id);
  const text = (id, value) => { field(id).textContent = value; };
  const labels = { momentum: "Momentum awal", volume: "Akselerasi volume", breakout: "Breakout", gainer: "Top Gainer" };
  const clock = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", hour: "2-digit", minute: "2-digit", second: "2-digit"
  });
  const signed = new Intl.NumberFormat("id-ID", { signDisplay: "exceptZero", maximumFractionDigits: 3 });
  const number = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 2 });
  const time = ms => Number.isSafeInteger(ms) && ms > 0 && ms < 8.64e15 ? clock.format(ms) + " WIB" : "";
  const fmt = (v, unit = "") => Number.isFinite(v) ? number.format(v) + unit : "—";
  const join = (...parts) => parts.filter(Boolean).join(" · ");
  const rows = list => Array.isArray(list) ? list.filter(row => typeof row?.market === "string") : [];
  const node = (tag, value, style = "") => {
    const result = document.createElement(tag);
    result.textContent = value;
    result.className = style;
    return result;
  };

  function change(pct) {
    const item = node("span", Number.isFinite(pct) ? signed.format(pct) + "%" : "—", "pnl-value");
    item.dataset.pnl = pct > 0 ? "gain" : pct < 0 ? "loss" : "flat";
    return item;
  }

  function gainer(row, index) {
    const item = document.createElement("li");
    item.append(node("small", String(index + 1)), node("strong", row.market), change(row.change_24h_pct));
    return item;
  }

  function signal(row) {
    const item = document.createElement("li");
    const title = node("div", "", "radar-title");
    title.append(node("strong", row.market), node("small", time(row.observed_ms)));
    const flags = Object.keys(labels).filter(key => Array.isArray(row.flags) && row.flags.includes(key));
    const badges = node("div", "", "radar-flags");
    for (const key of flags) badges.append(node("span", labels[key], "radar-" + key));
    item.append(title, badges);
    const metrics = node("div", "", "radar-metrics");
    for (const period of ["1m", "5m", "24h"]) {
      const metric = node("span", period === "24h" ? "24 jam " : period + " ");
      metric.append(change(row["change_" + period + "_pct"]));
      if (period !== "24h") metric.append(" · Vol " + fmt(row["volume_" + period + "_ratio"], "×"));
      metrics.append(metric);
    }
    item.append(metrics);
    const level = row.breakout_level ? "Level breakout " + row.breakout_level + " USDT" : "";
    const verdict = row.admitted === true ? "Lolos scanner" : row.trigger ? "Belum lolos scanner" : "Pantauan";
    item.append(node("small", join(verdict, row.trigger, level, row.reason)));
    return item;
  }

  function status(message, state) {
    text("status", message);
    field("status").dataset.state = state;
  }

  let expires;
  function render(data) {
    window.clearTimeout(expires);
    const stamp = time(data?.observed_ms);
    const age = Date.now() - data?.observed_ms;
    const current = data?.status === "running" && stamp && age >= -5000 && age < 25000;
    field("data").hidden = !current;
    text("time", stamp ? "Pemindaian terakhir " + stamp : "");
    if (!current) {
      if (data?.status === "finished") return status("Periode selesai", "waiting");
      if (data?.status === "waiting") return status("Menunggu data", "waiting");
      if (data?.status === "stale" || data?.status === "running") return status("Data terlambat", "waiting");
      return status("Data tidak tersedia", "offline");
    }
    expires = window.setTimeout(() => render({ status: "stale", observed_ms: data.observed_ms }), 25000 - age);
    status("Radar aktif", "ready");
    for (const key of Object.keys(labels)) text(key, fmt(data.counts?.[key]));
    text("coverage", join(
      "Harga " + fmt(data.quoted) + " dari " + fmt(data.total) + " pasangan USDT",
      "Data 1m siap " + fmt(data.minute_ready), "Data 5m siap " + fmt(data.five_ready),
      "Satu pasangan bisa memicu beberapa sinyal."
    ));
    const active = rows(data.signals);
    const top = rows(data.top).slice(0, 10);
    const recent = rows(data.recent);
    field("empty").hidden = active.length > 0;
    field("active").hidden = !active.length;
    field("active").replaceChildren(...active.map(signal));
    field("no-top").hidden = top.length > 0;
    field("top").hidden = !top.length;
    field("top").replaceChildren(...top.map(gainer));
    field("history").hidden = !recent.length;
    field("recent").replaceChildren(...recent.map(signal));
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
      const response = await fetch("/api/trading/live/radar", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)])
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) return window.location.replace("/login");
      if (!response.ok) throw new Error("Radar unavailable");
      const data = await response.json();
      if (!controller.signal.aborted && visible()) render(data);
    } catch {
      if (!controller.signal.aborted && visible()) render(null);
    } finally {
      request = null;
      if (visible()) timer = window.setTimeout(refresh, controller.signal.aborted ? 0 : 15000);
    }
  }

  function visibility() {
    root.hidden = field("link").hidden = strategy.hidden;
    if (visible()) {
      if (!request && !timer) refresh();
      return;
    }
    window.clearTimeout(timer);
    window.clearTimeout(expires);
    timer = null;
    request?.abort();
    field("data").hidden = true;
    text("time", "");
    status("Memuat radar", "waiting");
  }
  panel.addEventListener("dashboard:tab-activated", visibility);
  panel.addEventListener("dashboard:tab-deactivated", visibility);
  new MutationObserver(visibility).observe(strategy, { attributes: true, attributeFilter: ["hidden"] });
  document.addEventListener("visibilitychange", visibility);
  visibility();
})();

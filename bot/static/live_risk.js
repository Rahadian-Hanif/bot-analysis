(() => {
  "use strict";

  const panel = document.getElementById("live-trading-view");
  const strategy = document.getElementById("trading-strategy-link");
  const root = document.getElementById("live-risk");
  if (!panel || !strategy || !root) return;

  const el = id => document.getElementById("live-risk-" + id);
  const number = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 6 });
  const compact = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 3 });
  const exact = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 16 });
  const clock = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit"
  });
  const valid = v => (typeof v === "number" || typeof v === "string" && v.trim() !== "") && Number.isFinite(Number(v));
  const fmt = (v, suffix = "", signed = false) => {
    if (!valid(v)) return "—";
    const f = Math.abs(v) < .000001 ? exact :
      Math.abs(v) >= .001 && (suffix === "%" || suffix === " mnt") ? compact : number;
    return (signed && v > 0 ? "+" : "") + f.format(v) + suffix;
  };
  const time = ms => valid(ms) && ms > 0 && ms < 8.64e15 ? clock.format(Number(ms)) : "—";
  const join = (...values) => values.filter(Boolean).join(" · ");
  const text = (id, value) => { el(id).textContent = value; };
  const node = (tag, value) => {
    const element = document.createElement(tag);
    element.textContent = value;
    return element;
  };
  const tone = level => ({ low: "ok", medium: "warn", high: "bad" })[level] ?? "";
  const label = level => ({ low: "Rendah", medium: "Sedang", high: "Tinggi" })[level] ?? "—";
  const pnl = (target, value, suffix = "") => {
    target.classList.add("pnl-value");
    target.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "flat";
    target.textContent = fmt(value, suffix, true);
    return target;
  };
  const marketCell = (name, ...lines) => {
    const th = node("th", name || "—");
    th.scope = "row";
    for (const line of lines) if (line) th.append(node("small", line));
    return th;
  };

  function table(id, values, makeRow) {
    const rows = Array.isArray(values) ? values : [];
    el(id + "-empty").hidden = rows.length > 0;
    el(id + "-wrap").hidden = rows.length === 0;
    el(id).replaceChildren(...rows.map(makeRow));
  }

  function renderLearning(learning) {
    const {count, wins, losses, net_usdt, mean_pct} = learning;
    pnl(el("learning-total"), net_usdt, " USDT");
    const flat = count - wins - losses;
    text("outcomes", join(fmt(count) + " posisi", fmt(wins) + " untung", fmt(losses) + " rugi",
      flat > 0 && fmt(flat) + " impas"));
    text("mean", "Rata-rata per posisi " + fmt(mean_pct, "%", true));
    table("sells", learning.latest, item => {
      const tr = node("tr", "");
      const net = pnl(node("td", ""), item.net_usdt);
      net.append(node("small", fmt(item.return_pct, "%", true)));
      tr.append(marketCell(item.market, (item.legacy_time ? "≈ " : "") + time(item.closed_ms), item.trigger),
        node("td", fmt(item.hold_minutes, " mnt")), net);
      return tr;
    });
  }

  function renderRisk(risk) {
    const tiered = risk.mode === "tiered";
    const active = tiered;
    const cap = v => !active || !valid(v) ? "—" : Number(v) === 0 ? "Lewati" : fmt(v, " USDT");
    const latest = risk.latest;
    text("bounds", !active ? "" : join("Rendah " + cap(risk.limit_usdt),
      "Sedang " + cap(risk.medium_usdt), "Tinggi dilewati"));
    text("decision", !active ? "Pembatasan AI nonaktif" : !latest ? "Menunggu sinyal BUY" :
      join(latest.market, label(latest.level)));
    el("decision").dataset.tone = active && latest ? tone(latest.level) : "";
    text("latest", active && latest ? join("Penilaian terakhir", time(latest.observed_ms) + " WIB",
      latest.trigger, latest.level === "high" || valid(latest.cap_usdt) && Number(latest.cap_usdt) === 0 ? "BUY dilewati" :
        "Batas " + cap(latest.cap_usdt)) : "");
    text("reason", active && latest ? join(latest.reason, latest.neighbors > 0 &&
      fmt(latest.losses) + " dari " + fmt(latest.neighbors) + " pembanding rugi",
      valid(latest.mean_pct) && "Rata-rata " + fmt(latest.mean_pct, "%", true)) : "");
    text("policy", active ? "Penilaian per pasangan bisa berbeda dari keputusan untuk sinyal tertentu. " +
      "Ambang rugi harian " + fmt(risk.loss_limit_usdt, " USDT") + "." : "");
    table("markets", risk.markets, item => {
      const tr = node("tr", "");
      const level = node("td", label(item.level));
      level.dataset.tone = tone(item.level);
      tr.append(marketCell(item.market, fmt(item.wins) + "/" + fmt(item.count) + " untung"),
        pnl(node("td", ""), item.mean_pct, "%"), level, node("td", active && item.level === "high" ? "Lewati" : cap(item.cap_usdt)));
      return tr;
    });
  }

  function renderStop(stop, current) {
    const states = {
      off: ["Stop-limit nonaktif", ""], standby: ["Siaga · belum ada order", ""],
      submitting: ["Menunggu konfirmasi bursa", "warn"], open: ["Order terbuka di bursa", "ok"],
      partial: ["Order terisi sebagian", "warn"], canceling: ["Menunggu pembatalan", "warn"],
      unknown: ["Status order belum pasti", "bad"], fallback: ["Proteksi VPS", "warn"],
      filled: ["Order terisi", ""], ended: ["Order berakhir", ""]
    };
    const [state, style] = current && Array.isArray(states[stop.mode])
      ? states[stop.mode] : ["Status belum terverifikasi", "warn"];
    text("stop-state", state);
    el("stop-state").dataset.tone = style;
    text("stop-info", join(current && stop.market, stop.enabled && valid(stop.stop_pct) &&
      "Ambang " + fmt(stop.stop_pct, "%"), stop.enabled && valid(stop.offset_pct) &&
      "Jarak limit " + fmt(stop.offset_pct, "%")));
    const prices = [
      ["Jumlah aset", stop.quantity], ["Pemicu (USDT)", stop.stop_price], ["Limit (USDT)", stop.limit_price]
    ].filter(([, value]) => valid(value) && value > 0);
    el("stop-prices").hidden = !current || !prices.length || ["off", "standby"].includes(stop.mode);
    el("stop-prices").replaceChildren(...prices.map(([label, value]) => {
      const row = node("div", "");
      row.append(node("dt", label), node("dd", exact.format(value)));
      return row;
    }));
    text("stop-note", current ? join(stop.note, stop.updated_ms && time(stop.updated_ms) + " WIB")
      : "Periksa status order langsung di Tokocrypto.");
  }

  function status(message, state) {
    text("status", message);
    el("status").dataset.state = state;
  }

  function render(data) {
    const current = data?.status === "running";
    const available = (current || data?.status === "stale") && data.stop && data.risk && data.learning;
    el("data").hidden = !available;
    text("time", data?.observed_ms ? "Pembaruan " + time(data.observed_ms) + " WIB" : "");
    if (!available) {
      if (data?.status === "waiting") return status("Menunggu data", "waiting");
      return status("Status belum tersedia", "offline");
    }
    if (!current) status("Data terlambat", "waiting");
    else if (data.enabled === false) status("Trading dijeda", "waiting");
    else status("Data terkini", "ready");
    renderStop(data.stop, current);
    if (current && data.enabled === false && data.stop.mode === "fallback") {
      text("stop-state", "Worker dijeda");
      text("stop-note", "Proteksi VPS dijeda. Periksa order di Tokocrypto.");
    }
    renderRisk(data.risk);
    renderLearning(data.learning);
  }

  let timer;
  let request;
  const active = () => !panel.hidden && !strategy.hidden && document.visibilityState !== "hidden";

  async function refresh() {
    if (!active() || request) return;
    const controller = new AbortController();
    request = controller;
    try {
      const response = await fetch("/api/trading/live/risk", {
        cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)])
      });
      if (controller.signal.aborted) return;
      if (response.status === 401) return window.location.replace("/login");
      if (!response.ok) throw new Error("Risk report unavailable");
      const data = await response.json();
      if (!controller.signal.aborted && active()) render(data);
    } catch {
      if (!controller.signal.aborted) render(null);
    } finally {
      request = null;
      if (active()) timer = window.setTimeout(refresh, controller.signal.aborted ? 0 : 12000);
    }
  }

  function visibility() {
    root.hidden = el("link").hidden = strategy.hidden;
    window.clearTimeout(timer);
    if (!active()) {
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

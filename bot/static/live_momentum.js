(() => {
  "use strict";

  const byId = id => document.getElementById(id);
  const panel = byId("live-trading-view");
  const strategy = byId("trading-strategy-link");
  if (!panel || !strategy) return;

  const el = id => byId("live-early-" + id);
  const sell = id => byId("live-sell-eval-" + id);
  const numeric = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 3 });
  const absolute = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 5 });
  const signed = new Intl.NumberFormat("id-ID", { maximumFractionDigits: 5, signDisplay: "exceptZero" });
  const clock = new Intl.DateTimeFormat("id-ID", {
    timeZone: "Asia/Jakarta", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit"
  });
  const finite = Number.isFinite;
  const fmt = (n, suffix = "") => finite(n) ? numeric.format(n) + suffix : "—";
  const net = n => finite(n) ? signed.format(n) : "—";
  const time = ms => Number.isSafeInteger(ms) && ms > 0 && ms < 8.64e15 ? clock.format(ms) + " WIB" : "";
  const join = (...parts) => parts.filter(Boolean).join(" · ");
  const valid = (ms, age) => Boolean(time(ms)) && ms <= Date.now() + 5000 && Date.now() - ms < age;
  const visible = () => !panel.hidden && !strategy.hidden && !document.hidden;

  function node(tag, text, style = "") {
    const element = document.createElement(tag);
    element.textContent = text;
    element.className = style;
    return element;
  }

  function amount(element, value) {
    element.classList.add("pnl-value");
    element.dataset.pnl = value > 0 ? "gain" : value < 0 ? "loss" : "flat";
    element.textContent = net(value);
    return element;
  }

  function status(element, text, state = "waiting") {
    element.textContent = text;
    element.dataset.state = state;
  }

  function entry(row, recent) {
    const li = node("li", "");
    const lead = node("div", "");
    const confirmed = row.stage === "confirmed";
    const admitted = confirmed && row.admitted === true;
    const label = !confirmed ? "Sinyal awal · pantau saja"
      : admitted ? "Breakout · lolos scanner" : "Breakout · belum lolos scanner";
    const title = node("strong", row.market);
    lead.append(title, node("span", label, admitted && !recent ? "momentum-pass" : "subtle"),
      node("small", time(row.observed_ms)));
    const change = node("div", "");
    change.append(node("b", join("5 mnt " + fmt(row.momentum_5_pct, "%"), "Volume " + fmt(row.volume_ratio, "×"))),
      node("small", "Percepatan " + fmt(row.accel_5_pp, " poin persentase")));
    const cost = node("div", "");
    const threshold = node("b", "Impas " + fmt(row.required_bps, " bp"));
    if (finite(row.required_bps) && finite(row.allowed_bps) && row.required_bps > row.allowed_bps) {
      threshold.className = "momentum-limit";
    }
    cost.append(threshold, node("small", join("Batas " + fmt(row.allowed_bps, " bp"), "Spread " + fmt(row.spread_pct, "%"))));
    const prediction = node("div", "");
    if (finite(row.estimated_net_usdt)) {
      prediction.append(node("span", "Estimasi "), amount(node("b", ""), row.estimated_net_usdt),
        node("span", " USDT" + (row.minutes ? " · " + fmt(row.minutes, " mnt") : "")));
    } else {
      prediction.append(node("b", "Belum ada estimasi"));
    }
    const evidence = row.neighbors > 0 && finite(row.wins)
      ? fmt(row.wins) + "/" + fmt(row.neighbors) + " contoh untung" : "Pembanding belum cukup";
    prediction.append(node("small", join(evidence, row.qualified === true && "Lolos AI")));
    li.append(lead, change, cost, prediction);
    if (row.reason) li.append(node("small", row.reason, "momentum-reason"));
    return li;
  }

  let expireEarly;
  function renderEarly(data) {
    clearTimeout(expireEarly);
    el("data").hidden = true;
    el("time").textContent = time(data?.observed_ms);
    const badge = el("status");
    if (data?.status === "off") return status(badge, "Detektor nonaktif");
    if (data?.status === "waiting") return status(badge, "Menunggu data");
    if (data?.status === "finished" || finite(data?.ends_ms) && data.ends_ms <= Date.now()) {
      return status(badge, "Periode selesai");
    }
    if (data?.status === "stale" || data?.status === "running" && !valid(data.observed_ms, 25000)) {
      return status(badge, "Data terlambat");
    }
    if (data?.status !== "running" || !Array.isArray(data.active) || !Array.isArray(data.recent)) {
      return status(badge, "Data tidak tersedia", "offline");
    }
    const now = Date.now();
    const expiry = r => r.signal_ms + 1 + 60000;
    const isSignal = r => typeof r?.market === "string" && ["early", "confirmed"].includes(r.stage)
      && Number.isSafeInteger(r.signal_ms) && Number.isSafeInteger(r.observed_ms)
      && r.signal_ms < r.observed_ms && r.observed_ms <= data.observed_ms;
    const cutoff = Math.max(data.observed_ms, now);
    const signals = data.active.filter(isSignal);
    const active = signals.filter(r => expiry(r) > cutoff);
    // A live signal can expire between two polls. Move it to history immediately.
    const recent = signals.filter(r => expiry(r) <= cutoff).concat(data.recent.filter(isSignal))
      .filter(r => cutoff - r.observed_ms <= 3600000).slice(0, 120);
    status(badge, "Pemindaian aktif", "ready");
    el("mode").textContent = data.continuous_scan === true ? "24/7 · otomatis" : "Terjadwal";
    el("renew").textContent = data.continuous_scan === true
      ? time(data.renew_at_ms) && data.renew_at_ms > now ? "Perpanjangan " + time(data.renew_at_ms) : "Menunggu perpanjangan"
      : "Selesai " + (time(data.ends_ms) || "—");
    el("ready").textContent = fmt(data.ready) + " / " + fmt(data.total);
    el("trained").textContent = fmt(data.trained, " breakout");
    el("learned").textContent = time(data.learned_until_ms)
      ? "Hasil terakhir " + time(data.learned_until_ms) : "Menunggu hasil terukur";
    el("cost").textContent = fmt(data.base_bps, " bp") + " → " + fmt(data.max_bps, " bp");
    el("now").textContent = "Sinyal saat ini · " + fmt(active.length);
    el("active").hidden = !active.length;
    el("active").replaceChildren(...active.map(r => entry(r, false)));
    el("empty").hidden = active.length > 0;
    el("history").hidden = !recent.length;
    el("summary").textContent = "Riwayat satu jam terakhir (" + fmt(recent.length) + ")";
    el("recent").replaceChildren(...recent.map(r => entry(r, true)));
    el("data").hidden = false;
    const deadline = Math.min(data.observed_ms + 25000, data.ends_ms || Infinity, ...active.map(expiry));
    expireEarly = setTimeout(() => renderEarly(data), Math.max(1, deadline - now));
  }

  function renderSettled(live) {
    const ready = live?.status === "ok";
    const any = ready && live.matched > 0;
    sell("live").hidden = !any;
    sell("scope").textContent = !ready ? "Data posisi live belum tersedia."
      : !any ? "Belum ada posisi selesai dengan estimasi awal dan biaya final."
        : "Semua strategi multi-koin dengan estimasi awal dan biaya final. Nilai dalam USDT.";
    sell("last").textContent = "";
    if (!any) return;
    sell("count").textContent = fmt(live.wins) + " / " + fmt(live.matched);
    amount(sell("estimate"), live.estimated_usdt);
    amount(sell("net"), live.net_usdt);
    sell("mae").textContent = finite(live.mae_usdt) ? absolute.format(live.mae_usdt) : "—";
    const last = live.latest;
    if (last) sell("last").textContent = join("SELL terakhir dengan prediksi", last.market,
      last.legacy_time ? "Waktu perkiraan " + time(last.closed_ms) : time(last.closed_ms),
      "Durasi " + fmt(last.hold_minutes, " mnt"), "Prediksi " + fmt(last.horizon_minutes, " mnt") +
      " sebesar " + net(last.estimate_usdt) + " USDT", "Aktual " + net(last.net_usdt) + " USDT");
  }

  function simulation(row) {
    const tr = node("tr", "");
    const duration = node("th", fmt(row.minutes, " mnt"));
    duration.scope = "row";
    const cells = [duration, node("td", fmt(row.wins) + " / " + fmt(row.matched)),
      node("td", fmt(row.passed)), node("td", fmt(row.missed_wins)),
      amount(node("td", ""), row.mean_estimated_usdt), amount(node("td", ""), row.mean_net_usdt),
      amount(node("td", ""), row.net_usdt)];
    const headers = sell("table").querySelectorAll("thead th");
    cells.forEach((cell, index) => { cell.dataset.label = headers[index].textContent; });
    tr.append(...cells);
    return tr;
  }

  let expireSell;
  function renderSell(data) {
    clearTimeout(expireSell);
    sell("data").hidden = true;
    sell("time").textContent = time(data?.as_of_ms);
    const badge = sell("status");
    if (!data || !time(data.as_of_ms)) return status(badge, "Data tidak tersedia", "offline");
    if (!valid(data.as_of_ms, 120000)) return status(badge, "Evaluasi kedaluwarsa");
    const rows = Array.isArray(data.horizons) ? data.horizons.filter(r => finite(r?.minutes)) : [];
    const current = data.status === "running" && valid(data.observed_ms, 45000);
    if (current) status(badge, "Evaluasi tersedia", "ready");
    else if (data.status === "finished") status(badge, "Periode selesai");
    else if (data.status === "waiting") status(badge, "Menunggu simulasi");
    else if (["stale", "running"].includes(data.status)) status(badge, "Simulasi terlambat");
    else status(badge, "Simulasi tidak tersedia", "offline");
    renderSettled(data.live);
    const show = current && data.signals > 0 && rows.length > 0;
    sell("period").textContent = show ? join(fmt(data.signals) + " sinyal", "Sejak " + time(data.since_ms),
      "Maksimal 2.000 breakout dari 12.000 penolakan terbaru") : "Menunggu data simulasi yang mutakhir.";
    sell("table").hidden = !show;
    sell("rows").replaceChildren(...(show ? rows.map(simulation) : []));
    sell("note").textContent = show
      ? "Hanya sinyal dengan skor model dan hasil jual terukur yang dibandingkan. Total simulasi dihitung per durasi, terpisah dari saldo live."
      : "";
    sell("data").hidden = false;
    const deadline = Math.min(data.as_of_ms + 120000, current ? data.observed_ms + 45000 : Infinity);
    expireSell = setTimeout(() => renderSell(data), Math.max(1, deadline - Date.now()));
  }

  function poll(id, endpoint, render, interval) {
    let timer, request;
    async function refresh() {
      timer = null;
      if (request || !visible()) return;
      const controller = new AbortController();
      request = controller;
      try {
        const response = await fetch("/api/trading/live/" + endpoint, {
          cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)])
        });
        if (controller.signal.aborted) return;
        if (response.status === 401) return window.location.replace("/login");
        if (!response.ok) throw new Error("Report unavailable");
        const data = await response.json();
        if (!controller.signal.aborted && visible()) render(data);
      } catch {
        if (!controller.signal.aborted && visible()) render(null);
      } finally {
        request = null;
        if (visible()) timer = setTimeout(refresh, controller.signal.aborted ? 0 : interval);
      }
    }
    function sync() {
      byId(id).hidden = byId(id + "-link").hidden = strategy.hidden;
      if (visible()) {
        if (!timer && !request) refresh();
      } else {
        clearTimeout(timer);
        timer = null;
        request?.abort();
        render(null);
        status(byId(id + "-status"), "Memuat data");
      }
    }
    panel.addEventListener("dashboard:tab-activated", sync);
    panel.addEventListener("dashboard:tab-deactivated", sync);
    new MutationObserver(sync).observe(strategy, { attributes: true, attributeFilter: ["hidden"] });
    document.addEventListener("visibilitychange", sync);
    sync();
  }
  poll("live-early", "early-momentum", renderEarly, 10000);
  poll("live-sell-eval", "sell-evaluation", renderSell, 20000);
})();
